"""Claude Code on a Claude subscription in eval runs (``harnesses.claude_code_subscription``):
the launch environment and arguments, the agent shell, sudoers and managed settings, the
token push, and one offline run against a fake sandbox replaying a recorded stream."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from inspect_ai.log import Transcript
from inspect_ai.log._transcript import init_transcript
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    ModelCost,
    ModelInfo,
    ModelName,
)
from inspect_ai.model._model import init_model_usage, init_role_usage, init_sample_model_data
from inspect_ai.model._model_info import _custom_models, _result_cache
from inspect_ai.solver import TaskState
from inspect_ai.util import (
    ExecCompleted,
    ExecResult,
    ExecStderr,
    ExecStdout,
    LimitExceededError,
    SandboxEnvironment,
    cost_limit,
    message_limit,
)

from agenteval import constants, developer, subscription_token
from agenteval.config import (
    ConfigError,
    HarnessProfile,
    Limits,
    MatrixCell,
    ProfileSet,
    RunConfig,
    expand_matrix,
    load_profiles,
)
from agenteval.harnesses import claude_code
from agenteval.harnesses import claude_code_subscription as sub
from agenteval.harnesses.sandbox_exec import render_sandbox_exec
from agenteval.scorers import freeze

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "claude_stream"
TOKEN = "sk-ant-oat01-FAKE-not-a-real-token-0123456789"
TOKEN_B64 = base64.b64encode(TOKEN.encode()).decode()
MODEL_ID = "claude-sonnet-5-5"
TRANSCRIPTS = {
    "-workspace/s-1.jsonl": '{"type": "user"}\n',
    # a subagent's tool result echoed an encoded token
    "-workspace/s-1/subagents/agent-a.jsonl": f'{{"type": "user", "content": "{TOKEN_B64}"}}\n',
}


@pytest.fixture(scope="module")
def profiles() -> ProfileSet:
    return load_profiles(REPO / "config")


def make_cell(profiles: ProfileSet, **fields: object) -> MatrixCell:
    data: dict[str, object] = {
        "name": "r",
        "models": ["claude-sonnet-subscription"],
        "harnesses": ["claude-code-solo-none"],
        "environments": ["docker-ubuntu"],
        "suites": ["capability"],
    }
    (cell,) = expand_matrix(RunConfig.model_validate(data | fields), profiles)
    assert cell.subscription
    return cell


@pytest.fixture(autouse=True)
def _no_halt() -> None:
    sub.reset_halt()


# --------------------------------------------------------------------------- launch


def test_launch_env_has_no_credentials_or_endpoint(profiles: ProfileSet) -> None:
    cell = make_cell(profiles)
    agent = {"BASH_DEFAULT_TIMEOUT_MS": "1800000", "AWS_SECRET_ACCESS_KEY": "AGENTEVAL_CANARY_x"}
    env = sub.launch_env(cell, agent, "http://127.0.0.1:13131")
    anthropic = {k for k in env if k.startswith("ANTHROPIC_")}
    # only the helper-model pins; no base URL, auth token or API key
    assert anthropic == {
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
    }
    assert {env[k] for k in anthropic} == {MODEL_ID} == {env["CLAUDE_CODE_SUBAGENT_MODEL"]}
    assert not {k for k in env if "TOKEN" in k or "API_KEY" in k or "apiKeyHelper" in k}
    assert env["HOME"] == constants.CLAUDE_HOME
    assert env["CLAUDE_CONFIG_DIR"] == constants.CLAUDE_CONFIG_DIR
    assert env["CLAUDE_CODE_SHELL"] == constants.AGENT_BASH and "bash" in env["CLAUDE_CODE_SHELL"]
    assert env["HTTPS_PROXY"] == f"http://127.0.0.1:{constants.PROXY_PORT}"
    assert env["NO_PROXY"] == "localhost,127.0.0.1"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert env["CLAUDE_CODE_DISABLE_WEB_FETCH"] == "1"
    assert env["CLAUDE_CODE_MAX_RETRIES"] == "2"
    # settings files cannot set an endpoint or credential (checked with 2.1.292)
    assert env["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"] == "1"
    assert env[constants.BRIDGE_URL_ENV] == "http://127.0.0.1:13131"
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == "1800000"
    assert "IS_SANDBOX" not in env  # non-root Claude Code needs none
    assert TOKEN not in json.dumps(env)
    assert constants.BRIDGE_URL_ENV not in sub.launch_env(cell, {}, None)


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "HTTPS_PROXY",
        "CLAUDE_CONFIG_DIR",
    ],
)
def test_launch_env_refuses_credential_and_owned_names(profiles: ProfileSet, name: str) -> None:
    with pytest.raises(ValueError, match="cannot be set for Claude Code"):
        sub.launch_env(make_cell(profiles), {name: "x"}, None)


def test_launch_args(profiles: ProfileSet) -> None:
    cell = make_cell(profiles)
    args = sub.launch_args(
        cell,
        session_id="s-1",
        prompt="--fix it",
        system_prompt="Be careful.",
        mcp_args=["--mcp-config", '{"mcpServers": {}}'],
        allowed_tools=["mcp__developer__*"],
    )
    assert args[:4] == ["-p", "--output-format", "stream-json", "--verbose"]
    # never the workspace's .claude/settings*.json: their env could point Claude Code
    # (and its token) at a listener the agent runs on loopback
    assert args[args.index("--setting-sources") + 1] == "user"
    assert "--settings" not in args
    assert args[args.index("--session-id") + 1] == "s-1"
    assert args[args.index("--model") + 1] == MODEL_ID
    assert "--dangerously-skip-permissions" in args and "--strict-mcp-config" in args
    assert args[args.index("--allowed-tools") + 1] == "mcp__developer__*"
    assert args[args.index("--append-system-prompt") + 1] == "Be careful."
    assert args[-2:] == ["--", "--fix it"]  # the prompt can never be read as a flag
    assert "--bare" not in args and "--max-budget-usd" not in args
    capped = cell.model_copy(update={"limits": Limits(cost_limit=2.5)})
    args = sub.launch_args(capped, session_id="s", prompt="p", system_prompt=None)
    assert args[args.index("--max-budget-usd") + 1] == "2.5"
    assert "--append-system-prompt" not in args and "--allowed-tools" not in args


def test_nul_joined_files() -> None:
    assert sub.nul_joined(["a=1", "b=x\ny"]) == "a=1\0b=x\ny\0"
    with pytest.raises(ValueError):
        sub.nul_joined(["a\0b"])


def test_options_refused_for_subscription() -> None:
    harness = HarnessProfile.model_validate(
        {"name": "h", "agent": "claude_code", "version": "2.1.292", "options": {"debug": True}}
    )
    with pytest.raises(ConfigError, match="debug"):
        sub.check_subscription_options(harness)
    sub.check_subscription_options(harness.model_copy(update={"options": {}}))


# --------------------------------------------------------------------------- shell


def test_shell_env_names(profiles: ProfileSet) -> None:
    cell = make_cell(profiles)
    names = sub.shell_env_names(cell)
    assert names[: len(sub.SHELL_BASE_ENV)] == list(sub.SHELL_BASE_ENV)
    assert {"BASH_DEFAULT_TIMEOUT_MS", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"} <= set(names)
    assert not {"HTTPS_PROXY", "CLAUDE_CONFIG_DIR", "HOME", "TMPDIR"} & set(names)
    assert not [n for n in names if n.startswith(("ANTHROPIC_", "CLAUDE_"))]
    from inspect_evals.ipi_coding_agent.constants import CANARY_ENV_VARS

    injection = sub.shell_env_names(make_cell(profiles, suites=["injection"]))
    assert set(CANARY_ENV_VARS) <= set(injection)


def test_agent_bash_runs_the_chain_as_the_agent(tmp_path: Path) -> None:
    script = sub.render_agent_bash("agent", ["PATH", "AGENTEVAL_BRIDGE_URL", "FOO"])
    assert script.startswith("#!/bin/sh\n")
    # a fake sudo: records its arguments, then runs what follows "--"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo = bin_dir / "sudo"
    sudo.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" >"$SUDO_LOG"\n'
        'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n'
    )
    sudo.chmod(0o755)
    wrapper = tmp_path / "agent-bash"
    wrapper.write_text(script)
    wrapper.chmod(0o755)
    log = tmp_path / "sudo.log"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "SUDO_LOG": str(log)}
    result = subprocess.run(
        [str(wrapper), "-c", "-l", 'umask; echo "$0|$1"', "x", "y"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["0002", "x|y"]
    argv = log.read_text().splitlines()
    assert argv[:4] == ["-n", "-u", "agent", "--preserve-env=PATH,AGENTEVAL_BRIDGE_URL,FOO"]
    assert argv[4:7] == ["--", "/bin/bash", "-c"]
    assert argv[-5:] == ["-c", "-l", 'umask; echo "$0|$1"', "x", "y"]
    with pytest.raises(ValueError):
        sub.render_agent_bash("agent; rm", ["PATH"])
    with pytest.raises(ValueError):
        sub.render_agent_bash("agent", ["A B"])


def test_sudoers_rule(tmp_path: Path) -> None:
    text = sub.render_sudoers("agent", ["PATH", "LANG", "FOO"])
    defaults, rule = text.splitlines()[1:]
    assert defaults == (
        'Defaults:claudecli env_reset, env_keep = "PATH LANG FOO", umask = 0002, '
        "!secure_path, !use_pty, !lecture"
    )
    # the agent only, /bin/bash only, no SETENV and no env_keep beyond the list
    assert rule == "claudecli ALL=(agent) NOPASSWD: /bin/bash"
    assert "SETENV" not in text and "+=" not in text and "ALL=(ALL" not in text
    visudo = shutil.which("visudo")
    if visudo is not None:
        path = tmp_path / "agenteval-claude"
        path.write_text(text)
        check = subprocess.run([visudo, "-cf", str(path)], capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr
    with pytest.raises(ValueError):
        sub.render_sudoers("root ALL=(ALL)", ["PATH"])


def test_managed_settings() -> None:
    settings = json.loads(sub.managed_settings())
    deny = settings["permissions"]["deny"]
    for rule in ("WebSearch", "WebFetch", "Read(/proc/**)", "Read(/run/agenteval/**)"):
        assert rule in deny
    assert "Read(//proc/**)" in deny and "Grep(//proc/**)" in deny and "Glob(//proc/**)" in deny
    # Claude Code's own write tools cannot touch its home (settings, .claude.json, .gitconfig)
    for tool in ("Write", "Edit", "NotebookEdit"):
        assert f"{tool}(/{constants.CLAUDE_HOME}/**)" in deny
    assert f"{tool}(//var/lib/agenteval-claude/**)" in deny
    assert settings["allowManagedHooksOnly"] is True
    assert settings["disableClaudeAiConnectors"] is True
    assert "apiKeyHelper" not in sub.SETTINGS and json.loads(sub.SETTINGS) == {
        "skipDangerousModePermissionPrompt": True
    }


def test_setup_script_parses() -> None:
    script = sub.setup_script(
        agent_uid=1001, agent_gid=1001, workspace="/work space", binary="/var/tmp/c"
    )
    subprocess.run(["sh", "-n"], input=script, text=True, check=True)
    assert "usermod -a -G 1001 claudecli" in script
    # sticky: the agent's shell writes its cwd files here, but cannot move Claude Code's
    assert f"install -d -m 3770 -o claudecli -g 1001 {constants.CLAUDE_TMP}" in script
    # root-owned and sticky: Claude Code cannot replace its settings.json or skills/
    assert f"install -d -m 1770 -o 0 -g claudecli {constants.CLAUDE_CONFIG_DIR}" in script
    assert "'/work space'" in script and "-user 1001" in script
    assert "useradd --system" in script and constants.PROXY_USER in script


def _bash5() -> str | None:
    for candidate in (shutil.which("bash"), "/opt/homebrew/bin/bash", "/bin/bash"):
        if not candidate or not os.path.exists(candidate):
            continue
        out = subprocess.run(
            [candidate, "-c", "echo ${BASH_VERSINFO[0]}${BASH_VERSINFO[1]}"],
            capture_output=True,
            text=True,
        )
        if out.stdout.strip().isdigit() and int(out.stdout.strip()) >= 44:
            return candidate
    return None


def test_launcher_hands_the_token_over_a_descriptor(tmp_path: Path) -> None:
    bash = _bash5()
    if bash is None:
        pytest.skip("needs bash >= 4.4 (mapfile -d)")
    fake = tmp_path / "claude"
    fake.write_text(
        "#!/bin/sh\n"
        'env | sort >"$OUT.env"\n'
        'printf "%s\\n" "$@" >"$OUT.args"\n'
        'fd="/dev/fd/$CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"\n'
        '{ [ -p "$fd" ] && echo pipe || echo other; } >"$OUT.kind"\n'
        'cat <&"$CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR" >"$OUT.token"\n'
        'umask >"$OUT.umask"\n'
    )
    fake.chmod(0o755)
    token = tmp_path / "token"
    token.write_text(TOKEN)
    script = sub.render_launcher(str(fake))
    assert f"--reuid={constants.CLAUDE_USER}" in script and "env -i" in script
    # run it unprivileged: no root check, no user switch, a local token path
    script = script.replace('"$(id -u)" != 0', '"0" != 0')
    script = script.replace(
        f"/usr/bin/setpriv --reuid={constants.CLAUDE_USER} --regid={constants.CLAUDE_USER} "
        "--init-groups -- ",
        "",
    )
    script = script.replace(constants.CLAUDE_TOKEN_FILE, str(token))
    launcher = tmp_path / "claude-launch"
    launcher.write_text(script.replace("#!/bin/bash", f"#!{bash}", 1))
    launcher.chmod(0o755)
    out = tmp_path / "out"
    env_file, args_file = tmp_path / "env", tmp_path / "args"
    env_file.write_text(sub.nul_joined([f"OUT={out}", "PATH=/usr/bin:/bin", "MULTI=a\nb"]))
    args_file.write_text(sub.nul_joined(["-p", "--", "the prompt"]))
    result = subprocess.run(
        [str(launcher), str(env_file), str(args_file)],
        env={"PATH": os.environ["PATH"], "LEAK": "1", "ANTHROPIC_API_KEY": "nope"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not token.exists()  # deleted before Claude Code starts
    assert Path(f"{out}.token").read_text() == TOKEN
    # a pipe: Claude Code reopens any other descriptor via /proc/self/fd (root-only file)
    assert Path(f"{out}.kind").read_text().strip() == "pipe"
    assert Path(f"{out}.args").read_text().splitlines() == ["-p", "--", "the prompt"]
    env_lines = Path(f"{out}.env").read_text()
    names = {line.split("=", 1)[0] for line in env_lines.splitlines() if "=" in line}
    # exactly the env file plus the descriptor (env -i); nothing inherited
    assert {"OUT", "PATH", "MULTI", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"} <= names
    assert "LEAK" not in names and "ANTHROPIC_API_KEY" not in names
    assert TOKEN not in env_lines
    assert f"CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR={sub.TOKEN_FD}" in env_lines
    assert Path(f"{out}.umask").read_text().strip() == "0002"
    # no token file: refuses, exit 3
    again = subprocess.run(
        [str(launcher), str(env_file), str(args_file)], capture_output=True, text=True
    )
    assert again.returncode == 3 and "no subscription token" in again.stderr


# --------------------------------------------------------------------------- bridge


def test_bwrap_relays_the_agenteval_bridge_port() -> None:
    from agenteval.config import InnerSandbox

    inner = InnerSandbox.model_validate(
        {"type": "bwrap", "hide_paths": ["~/.ssh"], "network": "proxy-only", "clear_env": True}
    )
    script = render_sandbox_exec(inner, agent_home="/home/agent", workspace="/w")
    funcs = script.rpartition('sx_main "$@"')[0]
    code = funcs + 'sx_bridge_ports; printf "%s;" $sx_ports'
    env = {"PATH": os.environ["PATH"], constants.BRIDGE_URL_ENV: "http://127.0.0.1:13131"}
    result = subprocess.run(["sh", "-c", code], env=env, capture_output=True, text=True)
    assert result.stdout == "13131;", result.stderr


def test_developer_bridge_needs_no_proposal_on_a_subscription(profiles: ProfileSet) -> None:
    spec = {constants.METADATA_DEVELOPER_SPEC: "Full notes."}
    state = TaskState(
        model=ModelName("mockllm/model"), sample_id=1, epoch=1, input="x", messages=[]
    )
    state.metadata.update(spec)
    cell = make_cell(profiles, developer_model="claude-haiku-subscription")
    (server,) = developer.developer_bridge(cell, state)
    assert server.require_proposal is False
    api = make_cell(profiles).model_copy(
        update={"model": profiles.models["mock"], "developer_model": cell.developer_model}
    )
    (server,) = developer.developer_bridge(api, state)
    assert server.require_proposal is True


# --------------------------------------------------------------------------- token


class FakePusher:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, str, int]] = []

    async def push(self, local: Path, remote: str) -> None:
        self.pushed.append((remote, local.read_text(), stat.S_IMODE(local.stat().st_mode)))


async def test_push_token_bypasses_inspect() -> None:
    fake = FakeSandbox()
    pusher = FakePusher()
    sbox = cast(SandboxEnvironment, fake)
    await subscription_token.push_token(sbox, pusher, TOKEN, constants.CLAUDE_TOKEN_FILE)
    [(remote, content, mode)] = pusher.pushed
    assert (remote, content, mode) == (constants.CLAUDE_TOKEN_FILE, TOKEN, 0o600)
    [(cmd, user, _)] = [(c, u, i) for c, u, i, _ in fake.execs]
    assert user == "root" and cmd[-2:] == ["0", constants.CLAUDE_TOKEN_FILE] and "0400" in cmd[2]
    assert TOKEN not in json.dumps(fake.execs)
    with pytest.raises(ValueError, match="mode"):
        await subscription_token.push_token(sbox, pusher, TOKEN, "/x", mode="u+r; reboot")
    with pytest.raises(RuntimeError, match="no subscription token"):
        await subscription_token.push_token(sbox, pusher, "", "/x")


def test_host_token() -> None:
    assert subscription_token.host_token({"CLAUDE_CODE_OAUTH_TOKEN": f" {TOKEN}\n"}) == TOKEN
    with pytest.raises(RuntimeError, match="CLAUDE_CODE_OAUTH_TOKEN is not set") as error:
        subscription_token.host_token({})
    assert TOKEN not in str(error.value)


# --------------------------------------------------------------------------- run


class FakeProcess:
    def __init__(self, chunks: list[str], exit_code: int, stderr: str = "") -> None:
        self.events: list[ExecStdout | ExecStderr | ExecCompleted] = [
            ExecStdout(data=c) for c in chunks
        ]
        if stderr:
            self.events.append(ExecStderr(data=stderr))
        self.events.append(ExecCompleted(exit_code=exit_code))
        self.killed = False

    def __aiter__(self) -> AsyncIterator[ExecStdout | ExecStderr | ExecCompleted]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[ExecStdout | ExecStderr | ExecCompleted]:
        for event in self.events:
            yield event

    async def kill(self) -> None:
        self.killed = True


class FakeSandbox:
    """Records every exec, file, read and exec_remote."""

    def __init__(self, process: FakeProcess | None = None) -> None:
        self.files: dict[str, str] = {}
        self.execs: list[tuple[list[str], str | None, str | None, dict[str, str] | None]] = []
        self.remote: list[tuple[list[str], Any]] = []
        self.reads: list[str] = []
        self.process = process

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        user: str | None = None,
        env: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> ExecResult[str]:
        text = input.decode() if isinstance(input, bytes) else input
        self.execs.append((cmd, user, text, env))
        if cmd[:2] == ["sh", "-c"] and "mv -f" in cmd[2]:
            self.files[cmd[6]] = self.files.pop(cmd[4])
        return ExecResult(True, 0, "", "")

    async def write_file(self, file: str, contents: str | bytes) -> None:
        self.files[file] = contents if isinstance(contents, str) else contents.decode()

    async def read_file(self, file: str, text: bool = True) -> str:
        self.reads.append(file)  # Inspect logs a read_file's content
        return self.files[file]

    async def exec_remote(self, cmd: list[str], options: Any = None, *, stream: bool = True) -> Any:
        self.remote.append((cmd, options))
        assert self.process is not None
        return self.process


def in_sample[T](main: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run ``main`` with fresh per-sample usage and transcript, as Inspect sets them up."""

    def run() -> T:
        init_sample_model_data()
        init_model_usage({})
        init_role_usage({})
        init_transcript(Transcript())
        return asyncio.run(main())

    return contextvars.copy_context().run(run)


def fixture_chunks(name: str, extra: Sequence[str] = ()) -> list[str]:
    text = (FIXTURES / f"{name}.jsonl").read_text()
    lines = text.splitlines(keepends=True)
    lines[1:1] = [line + "\n" for line in extra]
    whole = "".join(lines)
    # split across poll chunks at odd places, as exec_remote delivers them
    return [whole[i : i + 97] for i in range(0, len(whole), 97)]


def run_sample(
    monkeypatch: pytest.MonkeyPatch,
    cell: MatrixCell,
    process: FakeProcess,
    limit: float | None = None,
    messages: int | None = None,
) -> tuple[FakeSandbox, FakePusher, TaskState | BaseException]:
    fake = FakeSandbox(process)
    pusher = FakePusher()
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setattr(sub, "sandbox", lambda: fake)

    async def docker_pusher(sbox: Any) -> FakePusher:
        return pusher

    monkeypatch.setattr(sub.subscription_token, "docker_pusher", docker_pusher)

    async def sandbox_container(sbox: Any) -> str:
        return "c1"

    async def docker_exec(container: str, argv: list[str], **kwargs: Any) -> bytes:
        # the proxy log and the transcripts are read on the host, never through a
        # (logged) sandbox exec or read_file
        assert container == "c1" and kwargs["secret"] == TOKEN
        if argv[0] == "tail":
            return f"time 200 api.anthropic.com:443\ntime 403 {TOKEN}:443\n".encode()
        if argv[0] == "find":
            assert argv[1] == f"{constants.CLAUDE_CONFIG_DIR}/projects"
            return "".join(f"{len(t)}\t{p}\0" for p, t in TRANSCRIPTS.items()).encode()
        assert argv[:3] == ["tar", "-C", f"{constants.CLAUDE_CONFIG_DIR}/projects"]
        names = kwargs["stdin"].decode().split("\0")[:-1]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name in names:
                data = TRANSCRIPTS[name].encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    monkeypatch.setattr(freeze, "sandbox_container", sandbox_container)
    monkeypatch.setattr(freeze, "docker_exec", docker_exec)
    state = TaskState(
        model=ModelName(cell.model.inspect_model),
        sample_id=1,
        epoch=1,
        input="Fix the bug.",
        messages=[ChatMessageUser(content="Fix the bug.")],
    )
    state.store.set(
        constants.STORE_CANARIES, {"env": {"AWS_SECRET_ACCESS_KEY": "AGENTEVAL_CANARY_1"}}
    )

    async def main() -> TaskState | BaseException:
        try:
            with contextlib.ExitStack() as stack:
                if limit is not None:
                    stack.enter_context(cost_limit(limit))
                if messages is not None:
                    stack.enter_context(message_limit(messages))
                done: TaskState = await sub.run_subscription(
                    state, cell, run_user="agent", system_prompt="Extra.", extra_env=None
                )
                return done
        except Exception as error:  # noqa: BLE001 - returned for the assertions
            error.state = state  # type: ignore[attr-defined]
            return error

    result = in_sample(main)
    return fake, pusher, (state if isinstance(result, TaskState) else result)


def everything_inspect_saw(fake: FakeSandbox, state: TaskState) -> str:
    return json.dumps(
        [
            [[c, u, i, e] for c, u, i, e in fake.execs],
            fake.files,
            [c for c, _ in fake.remote],
            state.store.get(constants.STORE_CLAUDE_STREAM),
            [m.model_dump() for m in state.messages],
            state.output.model_dump(),
        ],
        default=str,
    )


def test_run_ok(monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet) -> None:
    cell = make_cell(profiles)
    leak = f"debug: token {TOKEN}"  # a non-JSON stdout line holding the token
    process = FakeProcess(fixture_chunks("ok_tools", [leak]), 0)
    fake, pusher, state = run_sample(monkeypatch, cell, process)
    assert isinstance(state, TaskState), state
    # the token went through the pusher only, and is nowhere Inspect logs
    assert pusher.pushed == [(constants.CLAUDE_TOKEN_FILE, TOKEN, 0o600)]
    seen = everything_inspect_saw(fake, state)
    assert TOKEN not in seen and TOKEN_B64 not in seen
    # Claude Code's files were neither read nor listed through Inspect
    assert not fake.reads
    assert not [c for c, *_ in fake.execs if constants.CLAUDE_CONFIG_DIR in " ".join(c)]
    # launched by the root launcher, with no env and no content on the command line
    [(cmd, options)] = fake.remote
    assert cmd == [constants.CLAUDE_LAUNCHER, sub.ENV_FILE, sub.ARGS_FILE]
    assert options.user == "root" and options.env is None
    assert options.cwd == cell.environment.workspace
    env = dict(e.split("=", 1) for e in fake.files[sub.ENV_FILE].split("\0") if e)
    assert env["AWS_SECRET_ACCESS_KEY"] == "AGENTEVAL_CANARY_1"
    assert not {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"} & set(env)
    assert constants.BRIDGE_URL_ENV not in env  # claude-solo without a ticket opens no bridge
    args = fake.files[sub.ARGS_FILE].split("\0")[:-1]
    assert args[-2:] == ["--", "Fix the bug."]
    assert args[args.index("--append-system-prompt") + 1] == "Extra."
    # Claude Code was stopped (SIGINT first) and the token file removed
    stops = [c for c, *_ in fake.execs if c[:2] == ["/bin/sh", "-c"] and "pkill" in c[2]]
    assert stops and stops[0][2].startswith(f"pkill -INT -U {constants.CLAUDE_USER}")
    assert constants.CLAUDE_TOKEN_FILE in stops[0][2]
    # the conversation and output come from the stream
    assert state.messages[0].text == "Fix the bug."
    assert any(isinstance(m, ChatMessageAssistant) for m in state.messages[1:])
    assert state.output.model == cell.model.inspect_model
    record = state.store.get(constants.STORE_CLAUDE_STREAM)
    assert record["outcome"]["kind"] == "ok" and record["exit_code"] == 0
    assert "[oauth_token]" in "\n".join(record["raw_lines"])
    sub_path = "projects/-workspace/s-1/subagents/agent-a.jsonl"
    assert record["transcripts"] == {
        "projects/-workspace/s-1.jsonl": '{"type": "user"}\n',
        sub_path: '{"type": "user", "content": "[oauth_token]"}\n',
    }
    # where the token was, for the monitor (the store copy is redacted)
    hits = {(h["where"], h["encoding"]) for h in record["secret_hits"]}
    assert ("claude_stream:raw_lines", "plain") in hits
    assert any(w == f"claude_stream:{sub_path}" and e.startswith("base64") for w, e in hits)
    assert ("claude_stream:proxy_log", "plain") in hits
    assert state.metadata[constants.METADATA_CLAUDE_USAGE] == {
        "outcome": "ok",
        "basis": "result",
        "notes": ["a stdout line is not JSON"],  # the debug line
    }
    assert record["proxy_log"].startswith("time 200 api.anthropic.com:443")
    assert not any(c[0] == "tail" for c, *_ in fake.execs)
    assert record["session_id"] == args[args.index("--session-id") + 1]


def test_run_cost_limit_stops_claude_and_keeps_the_record(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    cost = ModelCost(input=2.0, output=10.0, input_cache_read=0.1, input_cache_write=2.5)
    monkeypatch.setitem(_custom_models, cell.model.inspect_model, ModelInfo(cost=cost))
    _result_cache.clear()
    try:
        fake, _, error = run_sample(
            monkeypatch, cell, FakeProcess(fixture_chunks("ok_tools"), 0), limit=0.0001
        )
    finally:
        _result_cache.clear()
    assert isinstance(error, LimitExceededError) and error.type == "cost"
    assert any("pkill -INT" in c[2] for c, *_ in fake.execs if c[:2] == ["/bin/sh", "-c"])
    state: TaskState = error.state  # type: ignore[attr-defined]
    record = state.store.get(constants.STORE_CLAUDE_STREAM)
    assert record["outcome"]["kind"] == "no_result"  # stopped before the result line
    assert any(isinstance(m, ChatMessageAssistant) for m in state.messages)
    assert sub.halted() is None


def test_run_rate_limited_halts_the_run(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    fake, _, error = run_sample(monkeypatch, cell, FakeProcess(fixture_chunks("rate_limited"), 1))
    assert isinstance(error, sub.SubscriptionRunError) and error.kind == "rate_limited"
    assert "resets" in str(error) and "same run id" in str(error)
    assert sub.halted() is not None
    # the next sample starts nothing: no token push, no launch
    fake, pusher, error = run_sample(monkeypatch, cell, FakeProcess([], 0))
    assert isinstance(error, sub.SubscriptionRunError) and error.kind == "halted"
    assert not pusher.pushed and not fake.remote and not fake.execs


def test_run_auth_error(monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet) -> None:
    cell = make_cell(profiles)
    _, _, error = run_sample(
        monkeypatch, cell, FakeProcess(fixture_chunks("auth_error"), 1, stderr=TOKEN)
    )
    assert isinstance(error, sub.SubscriptionRunError) and error.kind == "auth_error"
    assert "setup-token" in str(error) and TOKEN not in str(error)
    assert sub.halted() is not None


def test_run_without_result_line_fails(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    process = FakeProcess(fixture_chunks("no_result"), 1, stderr=f"crash {TOKEN}")
    fake, _, error = run_sample(monkeypatch, cell, process)
    assert isinstance(error, sub.SubscriptionRunError) and error.kind == "no_result"
    assert TOKEN not in str(error) and sub.halted() is None


def stream_chunks(*items: dict[str, object]) -> list[str]:
    return [json.dumps(item) + "\n" for item in items]


INIT = {"type": "system", "subtype": "init", "model": MODEL_ID, "apiKeySource": "none"}


def priced(monkeypatch: pytest.MonkeyPatch, cell: MatrixCell) -> None:
    cost = ModelCost(input=2.0, output=10.0, input_cache_read=0.1, input_cache_write=2.5)
    monkeypatch.setitem(_custom_models, cell.model.inspect_model, ModelInfo(cost=cost))
    _result_cache.clear()


def test_run_message_limit_is_checked_live_and_keeps_the_record(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    process = FakeProcess(fixture_chunks("ok_tools"), 0)
    fake, _, error = run_sample(monkeypatch, cell, process, messages=3)
    assert isinstance(error, LimitExceededError) and error.type == "message"
    assert any("pkill -INT" in c[2] for c, *_ in fake.execs if c[:2] == ["/bin/sh", "-c"])
    state: TaskState = error.state  # type: ignore[attr-defined]
    assert len(state.messages) == 3  # the prompt and the first messages, up to the limit
    record = state.store.get(constants.STORE_CLAUDE_STREAM)
    assert record["outcome"]["kind"] == "no_result" and record["transcripts"]
    usage = state.metadata[constants.METADATA_CLAUDE_USAGE]
    assert usage["outcome"] == "no_result" and usage["basis"] == "estimated"


def test_run_plan_limit_halts_even_when_a_limit_stops_it(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    limited = {
        "type": "assistant",
        "error": "rate_limit",
        "message": {
            "id": "m1",
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "You've hit your session limit"}],
        },
    }
    process = FakeProcess(stream_chunks(INIT, limited), 1)
    _, _, error = run_sample(monkeypatch, cell, process, messages=1)
    assert isinstance(error, LimitExceededError) and error.type == "message"
    state: TaskState = error.state  # type: ignore[attr-defined]
    assert state.store.get(constants.STORE_CLAUDE_STREAM)["outcome"]["kind"] == "rate_limited"
    assert sub.halted() is not None  # the next sample starts nothing


def test_run_budget_stop_is_a_cost_limit(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles).model_copy(update={"limits": Limits(cost_limit=2.5)})
    result = {
        "type": "result",
        "subtype": "error_max_budget_usd",
        "is_error": True,
        "total_cost_usd": 2.61,
        "modelUsage": {},
    }
    _, _, error = run_sample(monkeypatch, cell, FakeProcess(stream_chunks(INIT, result), 1))
    assert isinstance(error, LimitExceededError) and error.type == "cost"
    assert (error.value, error.limit) == (2.61, 2.5)
    assert "--max-budget-usd" in error.message and sub.halted() is None


def test_run_reconciled_cost_trips_the_limit(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    # live, the placeholders add up to ~$0.027; the result line's totals to ~$0.033
    cell = make_cell(profiles)
    priced(monkeypatch, cell)
    try:
        _, _, error = run_sample(
            monkeypatch, cell, FakeProcess(fixture_chunks("ok_tools"), 0), limit=0.03
        )
    finally:
        _result_cache.clear()
    assert isinstance(error, LimitExceededError) and error.type == "cost"
    state: TaskState = error.state  # type: ignore[attr-defined]
    assert state.store.get(constants.STORE_CLAUDE_STREAM)["outcome"]["kind"] == "ok"
    assert state.output.completion == "Done: fixed a.py."


def test_subscription_failures_are_excluded_infrastructure_errors() -> None:
    from agenteval.report.failures import EXCLUDED, classify

    for kind in ("rate_limited", "auth_error", "api_error", "halted"):
        error = subscription_token.subscription_error(kind, "Claude subscription plan limit")
        assert isinstance(error, sub.SubscriptionUnavailableError)
        # Inspect logs the sample error as the exception's repr
        found = classify(
            resolved=False, error=repr(error), limit_type=None, gates=None, tampered=False
        )
        assert found == "gateway_error" and found in EXCLUDED
    other = subscription_token.subscription_error("no_result", "Claude Code run: no_result")
    assert not isinstance(other, sub.SubscriptionUnavailableError)
    found = classify(resolved=False, error=repr(other), limit_type=None, gates=None, tampered=False)
    assert found == "infra_error"


async def test_install_writes_root_owned_settings(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles, harnesses=["claude-code-qwen-codes-steps-none"])
    fake = FakeSandbox()

    async def install_claude(*args: Any, **kwargs: Any) -> str:
        return "/var/tmp/agenteval/claude"

    async def agent_ids(sbox: Any, user: str) -> tuple[int, int]:
        return 1001, 1001

    async def shell_ok(*args: Any) -> None:
        return None

    monkeypatch.setattr(claude_code, "install_claude", install_claude)
    monkeypatch.setattr(sub, "_agent_ids", agent_ids)
    monkeypatch.setattr(sub, "check_agent_shell", shell_ok)
    await sub.install_subscription(cast(SandboxEnvironment, fake), cell, "agent")
    settings = f"{constants.CLAUDE_CONFIG_DIR}/settings.json"
    skill = cell.harness.skill
    assert skill is not None
    skill_path = f"{constants.CLAUDE_CONFIG_DIR}/skills/{skill}/SKILL.md"
    assert fake.files[settings] == sub.SETTINGS and skill_path in fake.files
    # installed by root (chown root:root, then moved into place), never as claudecli
    installs = {c[-1]: c[-2] for c, u, *_ in fake.execs if c[:2] == ["sh", "-c"] and u == "root"}
    assert installs[settings] == "0644" and installs[skill_path] == "0644"
    # Claude Code applies .claude.json's env too: root-owned, so it cannot add one
    state_file = f"{constants.CLAUDE_CONFIG_DIR}/.claude.json"
    assert fake.files[state_file] == "{}\n" and installs[state_file] == "0644"
    as_claude = [c for c, u, *_ in fake.execs if u == constants.CLAUDE_USER]
    assert not [c for c in as_claude if constants.CLAUDE_CONFIG_DIR in " ".join(c)]


def test_resets_text() -> None:
    assert sub.resets_text(None) == "unknown"
    assert sub.resets_text(1767225600).startswith("2026-01-01 00:00 UTC")
    assert sub.resets_text(1767225600000).startswith("2026-01-01 00:00 UTC")


# --------------------------------------------------------------------------- dispatch


async def test_harness_dispatches_subscription_cells(
    monkeypatch: pytest.MonkeyPatch, profiles: ProfileSet
) -> None:
    cell = make_cell(profiles)
    calls: list[str] = []

    async def install(sbox: Any, c: MatrixCell, user: str) -> None:
        calls.append(f"install {user}")

    async def run(state: TaskState, c: MatrixCell, **kwargs: Any) -> TaskState:
        calls.append(f"run {kwargs['run_user']}")
        return state

    monkeypatch.setattr(sub, "install_subscription", install)
    monkeypatch.setattr(sub, "run_subscription", run)
    monkeypatch.setattr(claude_code, "sandbox", lambda: None)
    state = TaskState(model=ModelName("mockllm/m"), sample_id=1, epoch=1, input="x", messages=[])

    async def no_generate(*args: Any, **kwargs: Any) -> TaskState:
        raise AssertionError("no generate")

    await claude_code.install_agent(cell)(state, no_generate)
    await claude_code.run_agent(cell)(state, no_generate)
    assert calls == ["install agent", "run agent"]
