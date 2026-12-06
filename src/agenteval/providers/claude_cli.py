"""``claude-cli/<Claude model id>``: the host's ``claude -p`` as a plain text model.

With a Claude subscription, host-side model calls (the simulated developer behind
``ask_developer``, the injection suite's grader) cannot go through Inspect's Anthropic
provider: Anthropic allows the login only for Claude Code itself. This provider runs the
unmodified Claude Code CLI on the host instead, once per call:

    claude -p --model <id> --output-format json --tools "" --setting-sources ""
           --strict-mcp-config --no-session-persistence --max-turns 1 --system-prompt <...>

- The prompt goes in on stdin: earlier turns rendered as a transcript, then the last user
  message. System messages become ``--system-prompt``.
- It runs in an empty working directory with a throwaway ``CLAUDE_CONFIG_DIR``, so it sees
  none of the user's settings, memory or files, and keeps no session.
- Its environment is a short allow-list of the host's (``PATH``, ``HOME``, locale, proxy
  and CA variables) without any ``ANTHROPIC_*`` variable, which would outrank the login.
  ``CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1`` makes Claude Code drop endpoint and credential
  variables from every settings file's ``env``, the host's managed (policy) settings
  included, which ``--setting-sources ""`` does not turn off (checked with 2.1.292: a
  managed ``ANTHROPIC_BASE_URL`` otherwise receives the token).
  The token (``CLAUDE_CODE_OAUTH_TOKEN`` on the host) is handed over through an inherited
  pipe named by ``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR``, so it is in no environment
  and no argument list.
- Usage comes from the JSON result (``modelUsage``, else ``usage``); Inspect prices it with
  the profile's ``pricing``. Errors are raised as ``ClaudeCliError`` (``auth_error``,
  ``rate_limited``, ``api_error``, ``error``), never with the token in the message, and are
  not retried. A plan limit or a refused login sets the run's halt latch
  (``subscription_token.halt``); from then on every call fails with kind ``halted``.

The binary is ``claude`` on the host's ``PATH``; ``AGENTEVAL_CLAUDE_BIN`` overrides it.
Policy note: this uses Claude Code as a plain text model, not as a coding agent; whether
that counts as ordinary use of Claude Code under Anthropic's terms is the user's call.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Mapping
from typing import Any, Literal

from inspect_ai.model import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    ModelAPI,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.tool import ToolChoice, ToolInfo

from agenteval import subscription_token
from agenteval.config import SUBSCRIPTION_TOKEN_ENV

CLAUDE_BIN_ENV = "AGENTEVAL_CLAUDE_BIN"
"""Host variable naming the ``claude`` binary (default: ``claude`` on ``PATH``)."""
TOKEN_FD_ENV = "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
DEFAULT_TIMEOUT = 300
"""Seconds one call may take when neither ``GenerateConfig.timeout`` nor the ``timeout``
model arg sets it."""
DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
SANDBOX_SYSTEM_PROMPT = "Follow the instructions at the start of the user's message."
"""``in_sandbox``: the only system prompt on the command line, which the agent can list."""
"""Replaces Claude Code's coding-agent prompt when the conversation has no system message."""
MAX_ERROR_CHARS = 500

ENV_KEEP = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "LANG",
        "TZ",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
    }
)
"""Host variables ``claude -p`` keeps (plus ``LC_*``): what it needs to start and to reach
Anthropic through a company proxy with a company CA."""

ErrorKind = Literal["auth_error", "rate_limited", "api_error", "error", "halted"]

AUTH_MARKERS = ("not logged in", "authentication_failed", "invalid api key", "oauth token", "401")
RATE_LIMIT_MARKERS = ("you've hit your", "rate_limit", "usage limit")


class ClaudeCliError(RuntimeError):
    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind: ErrorKind = kind


def claude_bin() -> str:
    return os.environ.get(CLAUDE_BIN_ENV) or "claude"


def claude_command(model: str, system_prompt: str) -> list[str]:
    return [
        claude_bin(),
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--tools",
        "",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--max-turns",
        "1",
        "--system-prompt",
        system_prompt,
    ]


def claude_env(
    config_dir: str, token_fd: int, host: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The child's environment: allow-listed host variables, never an ``ANTHROPIC_*``
    variable or the token itself, and the token's file descriptor."""
    source = os.environ if host is None else host
    env = {
        k: v
        for k, v in source.items()
        if (k in ENV_KEEP or k.startswith("LC_"))
        and not k.startswith("ANTHROPIC_")
        and k != SUBSCRIPTION_TOKEN_ENV
    }
    env |= {
        "CLAUDE_CONFIG_DIR": config_dir,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_RETRIES": "2",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        TOKEN_FD_ENV: str(token_fd),
    }
    return env


def render_prompt(messages: list[ChatMessage]) -> tuple[str, str]:
    """``(system prompt, prompt)`` for one ``claude -p`` call."""
    system = "\n\n".join(m.text for m in messages if isinstance(m, ChatMessageSystem))
    turns = [m for m in messages if not isinstance(m, ChatMessageSystem)]
    if not turns or not isinstance(turns[-1], ChatMessageUser):
        raise ValueError("claude-cli models need a conversation that ends with a user message")
    last = turns[-1].text
    if len(turns) == 1:
        return system or DEFAULT_SYSTEM_PROMPT, last
    transcript = "\n\n".join(f"<{m.role}>\n{m.text}\n</{m.role}>" for m in turns[:-1])
    prompt = (
        f"The conversation so far:\n\n{transcript}\n\nReply to the user's next message:\n\n{last}"
    )
    return system or DEFAULT_SYSTEM_PROMPT, prompt


def sandbox_prompt(system_prompt: str, prompt: str) -> str:
    """``in_sandbox``: the system prompt goes in on stdin, ahead of the conversation."""
    return f"<instructions>\n{system_prompt}\n</instructions>\n\n{prompt}"


def parse_result(stdout: str) -> dict[str, object] | None:
    """The ``result`` object of ``--output-format json`` (the last JSON line that is one)."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("type") == "result":
            return value
    return None


def _count(usage: Mapping[str, object], *keys: str) -> int:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int):
            return value
    return 0


def result_usage(result: Mapping[str, object]) -> ModelUsage:
    """Tokens of one call: ``modelUsage`` summed over its models, else ``usage``."""
    per_model, usage = result.get("modelUsage"), result.get("usage")
    entries: list[Mapping[str, object]] = []
    if isinstance(per_model, dict) and per_model:
        entries = [u for u in per_model.values() if isinstance(u, dict)]
    elif isinstance(usage, dict):
        entries = [usage]
    input_tokens = output_tokens = cache_read = cache_write = 0
    for u in entries:
        input_tokens += _count(u, "inputTokens", "input_tokens")
        output_tokens += _count(u, "outputTokens", "output_tokens")
        cache_read += _count(u, "cacheReadInputTokens", "cache_read_input_tokens")
        cache_write += _count(u, "cacheCreationInputTokens", "cache_creation_input_tokens")
    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens + cache_read + cache_write,
        input_tokens_cache_read=cache_read,
        input_tokens_cache_write=cache_write,
    )


def _redact(text: str, token: str) -> str:
    text = text.replace(token, "[token]") if token else text
    return text.strip()[:MAX_ERROR_CHARS]


def check_result(
    result: Mapping[str, object] | None, returncode: int, stderr: str, token: str
) -> str:
    """The answer text, or ``ClaudeCliError`` for a failed call (token redacted)."""
    if result is not None and not result.get("is_error") and returncode == 0:
        text = result.get("result")
        if isinstance(text, str):
            return text
    detail = " ".join(
        str(part)
        for part in (
            (result or {}).get("result") or "",
            (result or {}).get("errors") or "",
            stderr,
        )
        if part
    )
    lowered = detail.lower()
    reason = (result or {}).get("terminal_reason") or (result or {}).get("subtype")
    where = f"claude -p (exit {returncode}{f', {reason}' if reason else ''})"
    shown = _redact(detail, token) or "no output"
    if any(marker in lowered for marker in RATE_LIMIT_MARKERS):
        raise ClaudeCliError(
            "rate_limited", f"{where}: the Claude subscription's usage limit is reached: {shown}"
        )
    if any(marker in lowered for marker in AUTH_MARKERS):
        raise ClaudeCliError(
            "auth_error",
            f"{where}: the subscription login was refused (check {SUBSCRIPTION_TOKEN_ENV}, "
            f"from `claude setup-token`): {shown}",
        )
    if result is None:
        raise ClaudeCliError("error", f"{where}: no JSON result: {shown}")
    raise ClaudeCliError("api_error", f"{where}: {shown}")


class ClaudeCliAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        in_sandbox: bool = False,
        **model_args: Any,
    ) -> None:
        super().__init__(model_name, base_url, api_key, [], config or GenerateConfig())
        self.timeout = timeout
        self.in_sandbox = in_sandbox

    def max_connections(self) -> int:
        return 1  # one call at a time on a personal subscription

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        if tools:
            raise ValueError("claude-cli models take no tools")
        reason = subscription_token.halted()
        if reason is not None:
            raise ClaudeCliError("halted", f"claude-cli: not calling claude -p: {reason}")
        token = os.environ.get(SUBSCRIPTION_TOKEN_ENV, "")
        if not token:
            raise ClaudeCliError("auth_error", f"claude-cli models need {SUBSCRIPTION_TOKEN_ENV}")
        system_prompt, prompt = render_prompt(input)
        timeout = config.timeout or self.timeout
        if self.in_sandbox:
            from agenteval.harnesses.claude_code_subscription import developer_call

            command = claude_command(self.model_name, SANDBOX_SYSTEM_PROMPT)[1:]
            returncode, stdout, stderr = await developer_call(
                command, sandbox_prompt(system_prompt, prompt), timeout
            )
            return self._output(token, returncode, stdout, stderr)
        with (
            tempfile.TemporaryDirectory(prefix="agenteval-claude-cli-") as workdir,
            tempfile.TemporaryDirectory(prefix="agenteval-claude-config-") as config_dir,
        ):
            returncode, stdout, stderr = await _run(
                claude_command(self.model_name, system_prompt),
                prompt,
                token,
                cwd=workdir,
                config_dir=config_dir,
                timeout=timeout,
            )
        return self._output(token, returncode, stdout, stderr)

    def _output(self, token: str, returncode: int, stdout: str, stderr: str) -> ModelOutput:
        result = parse_result(stdout)
        try:
            text = check_result(result, returncode, stderr, token)
        except ClaudeCliError as error:
            if error.kind == "rate_limited":
                subscription_token.halt("Claude subscription plan limit reached (claude -p)")
            elif error.kind == "auth_error":
                subscription_token.halt("the Claude subscription login failed (claude -p)")
            raise
        output = ModelOutput.from_content(model=self.model_name, content=text)
        output.usage = result_usage(result or {})
        return output


async def _run(
    command: list[str], prompt: str, token: str, *, cwd: str, config_dir: str, timeout: int
) -> tuple[int, str, str]:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, token.encode())
    finally:
        os.close(write_fd)
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=claude_env(config_dir, read_fd),
                pass_fds=(read_fd,),
            )
        except FileNotFoundError:
            raise ClaudeCliError(
                "error",
                f"claude-cli: {command[0]} not found; install Claude Code on the host or set "
                f"{CLAUDE_BIN_ENV}",
            ) from None
    finally:
        os.close(read_fd)
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ClaudeCliError("error", f"claude -p did not answer within {timeout}s") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
