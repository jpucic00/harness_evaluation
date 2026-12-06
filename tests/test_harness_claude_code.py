"""Claude Code harness: config, agent arguments, subagent files and the OpenCode worker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    ContentImage,
    ContentText,
    ModelName,
    ModelUsage,
    get_model,
)
from inspect_ai.solver import TaskState
from inspect_ai.util import ExecResult, SandboxEnvironment

from agenteval import constants
from agenteval.config import (
    CLAUDE_BASH_MAX_TIMEOUT_MS,
    DEFAULT_AGENT_MODELS,
    ConfigError,
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    ProfileSet,
    RunConfig,
    SubagentDef,
    Subagents,
    SuiteSelection,
    expand_matrix,
    load_profiles,
)
from agenteval.harnesses import (
    check_harness,
    check_harness_options,
    claude_code,
    common,
    harness_solvers,
)
from agenteval.report.economics import usage_economics
from agenteval.run import plan as run_plan

REPO = Path(__file__).resolve().parents[1]
MAIN = ModelProfile(name="main", inspect_model="mockllm/model")
WORKER = ModelProfile(name="worker", inspect_model="mockllm/worker")
ENV = EnvironmentProfile(name="docker", provider="docker")


def harness(**subagents: object) -> HarnessProfile:
    data: dict[str, object] = {"name": "cc", "agent": "claude_code", "version": "2.1.292"}
    if subagents:
        data["subagents"] = subagents
    return HarnessProfile.model_validate(data)


def cell(h: HarnessProfile, worker: ModelProfile | None = None) -> MatrixCell:
    return MatrixCell(
        run="r",
        suite=SuiteSelection(name="capability"),
        model=MAIN,
        harness=h,
        environment=ENV,
        limits=Limits(),
        subagent_model=worker,
    )


# --------------------------------------------------------------------------- config


def test_shipped_profiles_load() -> None:
    profiles = load_profiles(REPO / "config")
    for name in ("claude-code-none", "claude-code-subagents-bwrap", "claude-code-opencode-none"):
        assert profiles.harnesses[name].agent == "claude_code"
    assert profiles.harnesses["claude-code-opencode-bwrap"].subagents is not None
    for name in ("claude-sonnet-api", "claude-sonnet-bedrock", "gateway-qwen", "mock-worker"):
        assert name in profiles.models


def test_subagents_only_for_claude_code() -> None:
    with pytest.raises(ValueError, match="only supported for agent: claude_code"):
        HarnessProfile.model_validate(
            {"name": "x", "agent": "opencode", "subagents": {"runner": "opencode", "model": "m"}}
        )


def test_subagent_names_and_runner_checked() -> None:
    with pytest.raises(ValueError, match="subagent name"):
        harness(
            runner="claude_code",
            model="m",
            agents={"Bad Name": {"description": "d", "prompt": "p"}},
        )
    with pytest.raises(ValueError, match="only used with runner: claude_code"):
        harness(runner="opencode", model="m", agents={"a": {"description": "d", "prompt": "p"}})


def _profiles(h: HarnessProfile) -> ProfileSet:
    return ProfileSet(
        models={
            "main": MAIN,
            "worker": WORKER,
            "other": WORKER.model_copy(update={"name": "other"}),
        },
        harnesses={h.name: h},
        environments={"docker": ENV},
    )


def _run(**extra: object) -> RunConfig:
    return RunConfig.model_validate(
        {
            "name": "r",
            "models": ["main"],
            "harnesses": ["cc"],
            "environments": ["docker"],
            "suites": ["capability"],
            **extra,
        }
    )


def test_expand_matrix_resolves_subagent_model() -> None:
    h = harness(runner="opencode", model="worker")
    (only,) = expand_matrix(_run(), _profiles(h))
    assert only.subagent_model == WORKER
    assert only.metadata()["agenteval"]["subagent_model"]["name"] == "worker"
    (overridden,) = expand_matrix(_run(subagent_model="other"), _profiles(h))
    assert overridden.subagent_model is not None and overridden.subagent_model.name == "other"


def test_expand_matrix_unknown_subagent_model() -> None:
    with pytest.raises(ConfigError, match="subagent model of harness 'cc'"):
        expand_matrix(_run(), _profiles(harness(runner="opencode", model="nope")))


def test_plain_harness_has_no_subagent_model() -> None:
    (only,) = expand_matrix(_run(), _profiles(harness()))
    assert only.subagent_model is None


# --------------------------------------------------------------------------- agent arguments


def test_agent_kwargs_plain() -> None:
    kwargs = claude_code.agent_kwargs(
        cell(harness()), user="agent", system_prompt="S", env={"A": "1"}
    )
    assert kwargs == {
        "cwd": "/workspace",
        "system_prompt": "S",
        "version": "sandbox",
        "user": "agent",
        "env": {"A": "1"},
    }


def test_agent_kwargs_claude_code_subagents() -> None:
    h = harness(
        runner="claude_code", model="worker", agents={"impl": {"description": "d", "prompt": "p"}}
    )
    worker = get_model("mockllm/worker")
    kwargs = claude_code.agent_kwargs(
        cell(h, WORKER), user="agent", system_prompt=None, env={}, worker=worker
    )
    assert kwargs["subagent_model"] == "mockllm/worker"
    assert kwargs["model_aliases"] == {worker.name: worker}
    assert "(impl)" in kwargs["system_prompt"]


def test_agent_kwargs_opencode_workers() -> None:
    h = harness(runner="opencode", model="worker")
    worker = get_model("mockllm/worker")
    kwargs = claude_code.agent_kwargs(
        cell(h, WORKER), user="agent", system_prompt=None, env={}, worker=worker
    )
    assert kwargs["model_aliases"] == {
        "openrouter/qwen/qwen3.8-27b": worker,
        "qwen/qwen3.8-27b": worker,
    }
    assert "subagent_model" not in kwargs
    assert "opencode-worker" in kwargs["system_prompt"]


def test_agent_kwargs_custom_instructions_and_reserved_options() -> None:
    h = harness(runner="opencode", model="worker", instructions="Use the worker.")
    kwargs = claude_code.agent_kwargs(
        cell(h, WORKER),
        user="agent",
        system_prompt=None,
        env={},
        worker=get_model("mockllm/worker"),
    )
    assert kwargs["system_prompt"] == "Use the worker."
    bad = HarnessProfile.model_validate(
        {"name": "cc", "agent": "claude_code", "options": {"model_aliases": {}}}
    )
    with pytest.raises(ValueError, match="set by agenteval"):
        claude_code.agent_kwargs(cell(bad), user="agent", system_prompt=None, env={})


def test_agent_kwargs_requires_resolved_worker() -> None:
    with pytest.raises(ValueError, match="not resolved"):
        claude_code.agent_kwargs(
            cell(harness(runner="opencode", model="worker")), user="a", system_prompt=None, env={}
        )


def test_check_options() -> None:
    def profile(options: dict[str, object]) -> HarnessProfile:
        return HarnessProfile.model_validate(
            {"name": "cc", "agent": "claude_code", "options": options}
        )

    # named parameters and the TypedDict keys of **deprecated_args are accepted
    check_harness_options(profile({"effort": "low", "auto_mode": True}))
    with pytest.raises(ConfigError, match=r"unknown options \['efort'\].*accepted: .*effort"):
        check_harness_options(profile({"efort": "low"}))
    with pytest.raises(ConfigError, match="set by agenteval"):
        check_harness_options(profile({"subagent_model": "x"}))


def test_factory_options_open_kwargs() -> None:
    def named(a: int, *, b: int = 0) -> None: ...

    def open_kwargs(a: int, **kwargs: object) -> None: ...

    assert common.factory_options(named) == {"a", "b"}
    assert common.factory_options(open_kwargs) is None
    # open **kwargs: only the reserved keys are rejected
    h = HarnessProfile.model_validate({"name": "h", "agent": "opencode", "options": {"zz": 1}})
    common.check_options(h, open_kwargs, frozenset({"user"}))
    with pytest.raises(ConfigError, match="set by agenteval"):
        common.check_options(
            h.model_copy(update={"options": {"user": "x"}}), open_kwargs, frozenset({"user"})
        )


def test_harness_solvers_dispatch() -> None:
    assert len(harness_solvers(cell(harness()))) == 3


# --------------------------------------------------------------------------- rendered files


def test_render_subagent_front_matter() -> None:
    text = claude_code.render_subagent(
        "reviewer",
        SubagentDef(description='Checks: "bugs"', prompt=" Review.\n", tools=["Read", "Grep"]),
    )
    assert text.startswith('---\nname: reviewer\ndescription: "Checks: \\"bugs\\""\n')
    assert 'tools: "Read, Grep"\n---\n\nReview.\n' in text


def test_render_wrapper_sets_config_dir() -> None:
    text = claude_code.render_wrapper("/opt/claude bin")
    assert claude_code.WRAPPER_MARKER in text
    assert "export CLAUDE_CONFIG_DIR" in text
    assert "'/opt/claude bin' \"$@\"" in text


WORKER_SETTINGS = Subagents(runner="opencode", model="worker")
SHELLS = ["/bin/sh"] + [p for p in [shutil.which("dash")] if p and p != os.path.realpath("/bin/sh")]
"""The guest's /bin/sh is dash (Ubuntu); test the worker with it too where it is installed."""


@pytest.fixture(params=SHELLS)
def shell(request: pytest.FixtureRequest) -> str:
    return str(request.param)


CATALOG_ID = DEFAULT_AGENT_MODELS["opencode"]
LOCAL_ID = CATALOG_ID.split("/", 1)[1]

# Fake OpenCode: records argv, stdin, config and env under $HOME/fake, then runs BODY.
FAKE_PREAMBLE = """#!/bin/sh
mkdir -p "$HOME/fake"
printf '%s\\n' "$@" >"$HOME/fake/args"
cat >"$HOME/fake/stdin"
cp "$OPENCODE_CONFIG" "$HOME/fake/config.json"
sx_bash=${OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS:-unset}
echo "KEY=${OPENROUTER_API_KEY:-unset} BASH=$sx_bash" >"$HOME/fake/env"
printf '%s' "${OPENCODE_CONFIG_CONTENT:-}" >"$HOME/fake/config-content.json"
echo "PROJECT=${OPENCODE_DISABLE_PROJECT_CONFIG:-unset} DIR=${OPENCODE_CONFIG_DIR:-unset}" \
    >"$HOME/fake/config-env"
"""


@dataclass
class Worker:
    script: Path
    env: dict[str, str]
    home: Path
    log: Path

    def run(
        self, *args: str, cwd: Path | None = None, input: str | None = None, timeout: float = 30
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.script), *args],
            env=self.env,
            cwd=cwd or self.home,
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def fake(self, name: str) -> str:
        return (self.home / "fake" / name).read_text()

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


def make_worker(
    shell: str,
    tmp_path: Path,
    body: str = "echo done\n",
    *,
    settings: Subagents = WORKER_SETTINGS,
    model: ModelProfile = WORKER,
    bash_timeout_ms: int | None = None,
    base_url: str | None = "http://localhost:3001",
) -> Worker:
    fake = tmp_path / "opencode"
    fake.write_text(FAKE_PREAMBLE + body)
    fake.chmod(0o755)
    log = tmp_path / ".local/state/agenteval/worker-log.jsonl"
    script = tmp_path / "opencode-worker"
    rendered = claude_code.render_worker(
        str(fake),
        ["/opt/node/bin"],
        settings=settings,
        model=model,
        log=str(log),
        bash_timeout_ms=bash_timeout_ms,
    )
    script.write_text(rendered.replace("#!/bin/sh", f"#!{shell}", 1))
    script.chmod(0o755)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "TMPDIR": str(tmp_path / "tmp")}
    if base_url is not None:
        env["ANTHROPIC_BASE_URL"] = base_url
    return Worker(script, env, tmp_path, log)


def git_repo(path: Path) -> Path:
    path.mkdir()
    (path / "a.txt").write_text("a\n")
    for cmd in (["init", "-q"], ["add", "a.txt"]):
        subprocess.run(["git", *cmd], cwd=path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=path,
        check=True,
    )
    return path


def gone(pid: int, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_worker_routes_through_bridge(shell: str, tmp_path: Path) -> None:
    worker = make_worker(shell, tmp_path, bash_timeout_ms=1_740_000)
    result = worker.run("fix", "the bug")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "done\n"
    assert worker.fake("args").splitlines() == [
        "run",
        "--model",
        CATALOG_ID,
        "--title=agenteval-worker",
        "--dangerously-skip-permissions",
    ]
    assert worker.fake("stdin") == "fix the bug\n"
    config = json.loads(worker.fake("config.json"))
    assert config["provider"] == {
        "openrouter": {
            "options": {"baseURL": "http://localhost:3001/v1", "headerTimeout": 3_600_000}
        }
    }
    assert "permission" not in config
    assert worker.fake("env").strip() == "KEY=sk-none BASH=1740000"
    assert not list((tmp_path / "tmp").iterdir())  # per-call dir removed


def test_worker_file_input_via_stdin(shell: str, tmp_path: Path) -> None:
    worker = make_worker(shell, tmp_path)
    spec = "".join(f'line {i}: $HOME `id` "quoted"\n' for i in range(9000))
    assert len(spec) > 200 * 1024
    (tmp_path / "spec.md").write_text(spec)
    result = worker.run("-f", str(tmp_path / "spec.md"))
    assert result.returncode == 0, result.stderr
    assert worker.fake("stdin") == spec
    args = worker.fake("args").splitlines()
    assert args[-1] == "--dangerously-skip-permissions" and len(args) == 5
    result = worker.run("-f", "-", input="from stdin\n")
    assert result.returncode == 0, result.stderr
    assert worker.fake("stdin") == "from stdin\n"
    assert worker.records()[-2]["prompt_bytes"] == len("from stdin\n")


def test_worker_read_only_uses_plan_agent_and_denies_edit(shell: str, tmp_path: Path) -> None:
    worker = make_worker(shell, tmp_path)
    worker.env["OPENCODE_CONFIG_DIR"] = str(tmp_path / "agent-config")
    result = worker.run("--read-only", "where is X?")
    assert result.returncode == 0, result.stderr
    args = worker.fake("args").splitlines()
    assert args[-2:] == ["--agent", "plan"]
    deny = {"edit": "deny", "bash": "deny"}
    content = json.loads(worker.fake("config-content.json"))
    assert content["permission"] == deny
    assert {a: c["permission"] for a, c in content["agent"].items()} == dict.fromkeys(
        ("build", "plan", "general", "explore"), deny
    )
    # project config is off and the caller's OPENCODE_* variables are dropped
    assert worker.fake("config-env") == "PROJECT=1 DIR=unset\n"
    assert worker.fake("stdin") == "where is X?\n"
    assert [r["read_only"] for r in worker.records()] == [True, True]
    worker.run("plain question")
    assert worker.fake("config-content.json") == ""
    assert worker.fake("config-env").startswith("PROJECT=unset ")


def test_worker_read_only_violation_logged(shell: str, tmp_path: Path) -> None:
    ws = git_repo(tmp_path / "ws")
    worker = make_worker(shell, tmp_path, 'echo changed >"$PWD/a.txt"\necho done\n')
    result = worker.run("--read-only", "-f", "-", cwd=ws, input="look only\n")
    assert result.returncode == 0, result.stderr
    assert "read-only worker changed files" in result.stderr
    assert (ws / "a.txt").read_text() == "changed\n"  # not reverted
    start, end = worker.records()
    assert end["readonly_violation"] is True
    assert start["tree"] != end["tree"]
    assert (
        subprocess.run(
            ["git", "status", "--porcelain"], cwd=ws, capture_output=True, text=True
        ).stdout
        == " M a.txt\n"
    )


def test_worker_log_records_trees_and_timing(shell: str, tmp_path: Path) -> None:
    ws = git_repo(tmp_path / "ws")
    worker = make_worker(shell, tmp_path, 'echo new >"$PWD/b.txt"\necho done\n')
    before = time.time()
    result = worker.run("add b", cwd=ws)
    assert result.returncode == 0, result.stderr
    start, end = worker.records()
    assert start["v"] == end["v"] == 1
    assert (start["event"], end["event"]) == ("start", "end")
    assert start["id"] == end["id"]
    assert start["model"] == CATALOG_ID
    assert Path(start["cwd"]).resolve() == ws.resolve()
    assert start["prompt_bytes"] == len("add b\n")
    assert isinstance(start["time"], int) and start["time"] >= int(before)
    assert isinstance(end["duration_s"], int) and end["duration_s"] >= 0
    assert end["time"] - start["time"] == end["duration_s"]
    assert re.fullmatch(r"[0-9a-f]{40}", start["tree"]) and re.fullmatch(
        r"[0-9a-f]{40}", end["tree"]
    )
    assert start["tree"] != end["tree"]
    assert (end["exit"], end["timeout"], end["leftover"]) == (0, None, 0)
    assert end["readonly_violation"] is False
    # the real index is untouched: b.txt is still untracked
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ws, capture_output=True, text=True
    )
    assert status.stdout == "?? b.txt\n"
    # outside a git work tree the trees are null
    result = worker.run("x", cwd=tmp_path / "tmp")
    assert worker.records()[-1]["tree"] is None


def test_worker_strips_think_blocks_and_keeps_exit_code(shell: str, tmp_path: Path) -> None:
    worker = make_worker(
        shell,
        tmp_path,
        'printf \'> build\\n<think signature="x">\\nplan\\n\\n</think>\\n'
        "Read a.py\\nkeep <think>inline</think>this\\nDone.\\n'\n"
        "exit 3\n",
    )
    result = worker.run("task")
    assert result.returncode == 3
    assert result.stdout == "> build\nRead a.py\nkeep this\nDone.\n"
    assert worker.records()[-1]["exit"] == 3


def test_worker_ignores_inherited_stdin(shell: str, tmp_path: Path) -> None:
    # OpenCode reads stdin to EOF; an inherited pipe that stays open must not hang it.
    worker = make_worker(shell, tmp_path, 'cat "$HOME/fake/stdin"\n')
    proc = subprocess.Popen(
        [str(worker.script), "task"],
        env=worker.env,
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.wait(timeout=10) == 0
        assert proc.stdout is not None and proc.stdout.read() == "task\n"
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        proc.kill()


def test_worker_stops_silent_opencode(shell: str, tmp_path: Path) -> None:
    settings = WORKER_SETTINGS.model_copy(update={"quiet_limit": 1})
    worker = make_worker(shell, tmp_path, "exec sleep 30\n", settings=settings)
    result = worker.run("task", timeout=20)
    assert result.returncode == 124
    assert "printed nothing for 1s" in result.stderr
    end = worker.records()[-1]
    assert (end["exit"], end["timeout"]) == (124, "quiet")


def test_worker_wall_limit_kills_group(shell: str, tmp_path: Path) -> None:
    settings = WORKER_SETTINGS.model_copy(update={"time_limit": 2, "quiet_limit": 10})
    body = 'sleep 60 &\necho $! >"$HOME/fake/child"\necho started\nwait\n'
    worker = make_worker(shell, tmp_path, body, settings=settings)
    result = worker.run("task", timeout=30)
    assert result.returncode == 124
    assert "ran for 2s" in result.stderr
    assert gone(int(worker.fake("child")))
    end = worker.records()[-1]
    assert (end["exit"], end["timeout"]) == (124, "wall")


def test_worker_no_wall_limit_when_unset(shell: str, tmp_path: Path) -> None:
    assert "sx_wall=''" in claude_code.render_worker(
        "/bin/true", [], settings=WORKER_SETTINGS, model=WORKER, log="/l"
    )
    worker = make_worker(shell, tmp_path, "echo hi\nsleep 2\necho done\n")
    result = worker.run("task", timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "hi\ndone\n"
    assert worker.records()[-1]["timeout"] is None


def test_worker_kills_leftover_processes(shell: str, tmp_path: Path) -> None:
    body = 'sleep 60 >/dev/null 2>&1 &\necho $! >"$HOME/fake/child"\necho done\n'
    worker = make_worker(shell, tmp_path, body)
    result = worker.run("task", timeout=30)
    assert result.returncode == 0, result.stderr
    assert gone(int(worker.fake("child")))
    assert worker.records()[-1]["leftover"] == 1


def test_worker_parent_killed_leaves_no_orphan(shell: str, tmp_path: Path) -> None:
    body = (
        'sleep 60 &\necho $! >"$HOME/fake/child"\necho $$ >"$HOME/fake/self"\necho started\nwait\n'
    )
    worker = make_worker(shell, tmp_path, body)
    proc = subprocess.Popen(
        [str(worker.script), "task"],
        env=worker.env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child = tmp_path / "fake" / "child"
    deadline = time.monotonic() + 10
    while not (child.exists() and child.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.1)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 143
    assert gone(int(worker.fake("child")))
    assert gone(int(worker.fake("self")))
    end = worker.records()[-1]
    # OpenCode itself is not counted, only what it started
    assert end["event"] == "end" and end["exit"] == 143 and end["leftover"] == 1


DETACHED_CHILD = (
    "perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' sleep 60 >/dev/null 2>&1 &\n"
    'echo $! >"$HOME/fake/child"\n'
)
"""Starts a child in a session of its own, as OpenCode's shell tool does (detached spawn)."""


def test_worker_kills_detached_children_on_limit(shell: str, tmp_path: Path) -> None:
    settings = WORKER_SETTINGS.model_copy(update={"time_limit": 2, "quiet_limit": 10})
    worker = make_worker(
        shell, tmp_path, DETACHED_CHILD + "echo started\nwait\n", settings=settings
    )
    result = worker.run("task", timeout=30)
    assert result.returncode == 124
    assert gone(int(worker.fake("child")))
    end = worker.records()[-1]
    assert (end["timeout"], end["leftover"]) == ("wall", 1)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc (Linux guests)")
def test_worker_kills_detached_children_after_exit(shell: str, tmp_path: Path) -> None:
    # The child outlives OpenCode and is re-parented: only the call's environment marker
    # still ties it to the call.
    worker = make_worker(shell, tmp_path, DETACHED_CHILD + "echo done\n")
    result = worker.run("task", timeout=30)
    assert result.returncode == 0, result.stderr
    assert gone(int(worker.fake("child")))
    assert worker.records()[-1]["leftover"] == 1


def test_worker_call_cap_holds_for_concurrent_calls(shell: str, tmp_path: Path) -> None:
    settings = WORKER_SETTINGS.model_copy(update={"max_calls": 1})
    worker = make_worker(shell, tmp_path, "sleep 1\necho done\n", settings=settings)
    repo = git_repo(tmp_path / "repo")
    (repo / "big.bin").write_bytes(os.urandom(4 * 1024 * 1024))  # slows the tree hash
    procs = [
        subprocess.Popen(
            [str(worker.script), "task"],
            env=worker.env,
            cwd=repo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(2)
    ]
    assert sorted(proc.wait(timeout=30) for proc in procs) == [0, 3]
    assert sorted(r["event"] for r in worker.records()) == ["end", "refused", "start"]


def test_worker_log_escapes_paths(shell: str, tmp_path: Path) -> None:
    odd = tmp_path / 'back\\slash "quoted"\ttab'
    odd.mkdir()
    worker = make_worker(shell, tmp_path)
    assert worker.run("task", cwd=odd).returncode == 0
    assert worker.records()[0]["cwd"] == os.path.realpath(odd)


def test_worker_call_cap(shell: str, tmp_path: Path) -> None:
    settings = WORKER_SETTINGS.model_copy(update={"max_calls": 1})
    worker = make_worker(shell, tmp_path, settings=settings)
    assert worker.run("one").returncode == 0
    (tmp_path / "fake" / "args").unlink()
    result = worker.run("two")
    assert result.returncode == 3
    assert "limit of 1 worker calls" in result.stderr
    assert not (tmp_path / "fake" / "args").exists()  # OpenCode was not started
    assert [r["event"] for r in worker.records()] == ["start", "end", "refused"]
    assert worker.records()[-1]["max_calls"] == 1


@pytest.mark.parametrize("base_url", [None, "https://api.anthropic.com", "http://evil:3001"])
def test_worker_refuses_non_bridge_url(shell: str, tmp_path: Path, base_url: str | None) -> None:
    result = make_worker(shell, tmp_path, base_url=base_url).run("task")
    assert result.returncode == 2
    assert "model bridge" in result.stderr


def test_worker_prefers_agenteval_bridge_url(shell: str, tmp_path: Path) -> None:
    # a subscription orchestrator has no bridge ANTHROPIC_BASE_URL; AGENTEVAL_BRIDGE_URL wins
    worker = make_worker(shell, tmp_path, base_url="https://api.anthropic.com")
    worker.env[constants.BRIDGE_URL_ENV] = "http://127.0.0.1:13131"
    result = worker.run("task")
    assert result.returncode == 0, result.stderr
    config = json.loads(worker.fake("config.json"))
    assert config["provider"]["openrouter"]["options"]["baseURL"] == "http://127.0.0.1:13131/v1"
    # a bad AGENTEVAL_BRIDGE_URL is refused, not skipped for ANTHROPIC_BASE_URL
    (tmp_path / "bad").mkdir()
    bad = make_worker(shell, tmp_path / "bad")
    bad.env[constants.BRIDGE_URL_ENV] = "https://api.anthropic.com"
    result = bad.run("task")
    assert result.returncode == 2 and "AGENTEVAL_BRIDGE_URL" in result.stderr


@pytest.mark.parametrize(
    "args", [[], ["-f"], ["--bogus", "x"], ["-f", "spec.md", "extra"], ["--read-only"]]
)
def test_worker_usage_message(shell: str, tmp_path: Path, args: list[str]) -> None:
    result = make_worker(shell, tmp_path).run(*args)
    assert result.returncode == 2 and "usage" in result.stderr


def test_worker_catalog_id_from_agent_models(shell: str, tmp_path: Path) -> None:
    assert claude_code.worker_model_id(WORKER) == CATALOG_ID
    custom = ModelProfile(
        name="gpt", inspect_model="openai/gpt-x", agent_models={"opencode": "openai/gpt-x"}
    )
    assert claude_code.worker_model_id(custom) == "openai/gpt-x"
    # the bridge aliases the catalog id and the provider-local id OpenCode sends
    worker = get_model("mockllm/worker")
    _, aliases = claude_code.subagent_routing(
        harness(runner="opencode", model="gpt"), custom, worker
    )
    assert aliases == {"openai/gpt-x": worker, "gpt-x": worker}
    script = make_worker(shell, tmp_path, model=custom)
    assert script.run("task").returncode == 0
    assert worker_args(script)[2] == "openai/gpt-x"
    assert list(json.loads(script.fake("config.json"))["provider"]) == ["openai"]
    # OpenCode can only reach the bridge through chat-completions providers
    anthropic = ModelProfile(
        name="a", inspect_model="anthropic/x", agent_models={"opencode": "anthropic/x"}
    )
    with pytest.raises(ConfigError, match="provider must be one of"):
        check_harness(harness(runner="opencode", model="a"), anthropic)
    check_harness(harness(runner="opencode", model="gpt"), custom)
    bad_env = harness(runner="opencode", model="gpt").model_copy(
        update={"env": {"OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS": "29m"}}
    )
    with pytest.raises(ConfigError, match="whole milliseconds"):
        check_harness(bad_env, custom)


def worker_args(worker: Worker) -> list[str]:
    return worker.fake("args").splitlines()


# --------------------------------------------------------------------------- skills and modes

SKILLS = REPO / "src" / "agenteval" / "guest" / "skills"


def skill_harness(skill: str = "qwen-explores", **extra: object) -> HarnessProfile:
    data: dict[str, object] = {
        "name": "cc-skill",
        "agent": "claude_code",
        "version": "2.1.292",
        "mode": "qwen-explores",
        "skill": skill,
        "subagents": {"runner": "opencode", "model": "worker"},
        **extra,
    }
    return HarnessProfile.model_validate(data)


def test_skill_files_valid() -> None:
    dirs = sorted(p for p in SKILLS.iterdir() if p.is_dir() and p.name != "__pycache__")
    assert [d.name for d in dirs] == ["qwen-codes-spec", "qwen-codes-steps", "qwen-explores"]
    assert not (SKILLS / "__init__.py").exists()
    for directory in dirs:
        text, sha = claude_code.render_skill(skill_harness(directory.name))
        assert "@@" not in text
        assert sha == hashlib.sha256(text.encode()).hexdigest()
        _, front, body = text.split("---\n", 2)
        meta = yaml.safe_load(front)
        assert meta["name"] == directory.name
        assert isinstance(meta["description"], str) and meta["description"]
        assert "disable-model-invocation" not in meta
        assert "opencode-worker" in body
    # the shipped mode profiles name shipped skills
    for profile in load_profiles(REPO / "config").harnesses.values():
        check_harness(profile)


def test_render_skill_bakes_worker_settings() -> None:
    h = skill_harness(
        subagents={"runner": "opencode", "model": "worker", "time_limit": 600, "max_calls": 2},
        env={"BASH_DEFAULT_TIMEOUT_MS": "660000", "BASH_MAX_TIMEOUT_MS": "660000"},
    )
    text, _ = claude_code.render_skill(h)
    assert "timeout of 660000 ms" in text
    assert "at most 2 worker call(s)" in text
    text, _ = claude_code.render_skill(skill_harness())
    assert f"timeout of {CLAUDE_BASH_MAX_TIMEOUT_MS} ms" in text
    assert "no fixed limit" in text


def test_delegation_note_none_with_skill() -> None:
    assert claude_code.delegation_note(skill_harness()) is None
    assert claude_code.delegation_note(harness(runner="opencode", model="w")) is not None
    kwargs = claude_code.agent_kwargs(
        cell(skill_harness(), WORKER),
        user="agent",
        system_prompt=None,
        env={},
        worker=get_model("mockllm/worker"),
    )
    assert "system_prompt" not in kwargs  # slash invocation: nothing in the system prompt
    kwargs = claude_code.agent_kwargs(
        cell(skill_harness(skill_invocation="system_prompt"), WORKER),
        user="agent",
        system_prompt="Task rules.",
        env={},
        worker=get_model("mockllm/worker"),
    )
    assert kwargs["system_prompt"] == "Task rules.\n\nUse the /qwen-explores skill for this task."


def test_skills_option_reserved() -> None:
    h = HarnessProfile.model_validate(
        {"name": "cc", "agent": "claude_code", "options": {"skills": ["x"]}}
    )
    with pytest.raises(ConfigError, match=r"options \['skills'\] are set by agenteval"):
        check_harness_options(h)


def test_unknown_skill_rejected_without_options() -> None:
    h = skill_harness("no-such-skill")
    assert not h.options
    with pytest.raises(ConfigError, match="unknown skill 'no-such-skill'"):
        run_plan.check_harnesses([cell(h, WORKER)])
    run_plan.check_harnesses([cell(skill_harness(), WORKER)])


class FakeSandbox:
    """Answers ``getent`` with the home, runs nothing else; records execs and files."""

    def __init__(self, home: str = "/home/agent") -> None:
        self.home = home
        self.files: dict[str, str] = {}
        self.execs: list[tuple[list[str], str | None, str | None]] = []

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        user: str | None = None,
        **kwargs: Any,
    ) -> ExecResult[str]:
        text = input.decode() if isinstance(input, bytes) else input
        self.execs.append((cmd, user, text))
        if "getent" in " ".join(cmd):
            return ExecResult(True, 0, self.home + "\n", "")
        if cmd[:2] == ["sh", "-c"] and 'cat >"$1"' in cmd[2] and text is not None:
            self.files[cmd[-1]] = text
        return ExecResult(True, 0, "", "")

    async def write_file(self, file: str, contents: str | bytes) -> None:
        self.files[file] = contents if isinstance(contents, str) else contents.decode()

    async def read_file(self, file: str, text: bool = True) -> str:
        return self.files[file]


def patch_install(monkeypatch: pytest.MonkeyPatch) -> None:
    async def binary(*args: Any) -> str:
        return "/var/tmp/claude"

    async def wrapper(*args: Any, **kwargs: Any) -> None:
        return None

    async def opencode_setup(*args: Any) -> tuple[str, list[str]]:
        return "/var/tmp/opencode", ["/var/tmp/node/bin"]

    monkeypatch.setattr(claude_code, "ensure_agent_binary_installed", binary)
    monkeypatch.setattr(claude_code, "install_wrapper", wrapper)
    monkeypatch.setattr(claude_code, "ensure_opencode_setup", opencode_setup)


async def test_install_claude_writes_skill_before_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_install(monkeypatch)
    fake = FakeSandbox()
    sbox = cast(SandboxEnvironment, fake)
    h = skill_harness()
    await claude_code.install_claude(sbox, h, "agent", subagent_model=WORKER)
    path = "/home/agent/.claude/skills/qwen-explores/SKILL.md"
    assert fake.files[path] == claude_code.render_skill(h)[0]
    assert next(user for cmd, user, _ in fake.execs if cmd[-1] == path) == "agent"
    worker = fake.files[f"{claude_code.OPENCODE_WORKER}.agenteval-tmp"]
    assert worker == claude_code.render_worker(
        "/var/tmp/opencode",
        ["/var/tmp/node/bin"],
        settings=WORKER_SETTINGS,
        model=WORKER,
        log=f"/home/agent/{claude_code.WORKER_LOG}",
    )
    # dev sessions keep the user's ~/.claude untouched
    dev = FakeSandbox()
    await claude_code.install_claude(
        cast(SandboxEnvironment, dev),
        h,
        "agent",
        subagent_model=WORKER,
        seed_settings=False,
        write_skills=False,
    )
    assert not [f for f in dev.files if "/.claude/" in f]
    with pytest.raises(ValueError, match="subagent model not resolved"):
        await claude_code.install_claude(sbox, h, "agent")
    # the harness chain installs (skill included) before the monitor baseline
    from inspect_ai._util.registry import registry_unqualified_name

    from agenteval.suites.capability import harness_chain

    chain = [registry_unqualified_name(s) for s in harness_chain(cell(h, WORKER))]
    assert (
        chain.index("install_agent") < chain.index("snapshot_baseline") < chain.index("run_agent")
    )


async def _run_agent(monkeypatch: pytest.MonkeyPatch, h: HarnessProfile) -> TaskState:
    fake = FakeSandbox()
    fake.files[claude_code.OPENCODE_WORKER] = "#!/bin/sh\n# worker\n"
    monkeypatch.setattr(claude_code, "sandbox", lambda: fake)
    monkeypatch.setattr(claude_code, "claude_code", lambda **kwargs: "agent")

    async def solve(state: TaskState, generate: Any) -> TaskState:
        return state

    monkeypatch.setattr(claude_code, "as_solver", lambda agent: solve)
    state = TaskState(
        model=ModelName("mockllm/model"),
        sample_id=1,
        epoch=1,
        input="Fix the bug.",
        messages=[ChatMessageSystem(content="sys"), ChatMessageUser(content="Fix the bug.")],
    )

    async def no_generate(state: TaskState, *args: Any, **kwargs: Any) -> TaskState:
        raise AssertionError("no generate")

    return await claude_code.run_agent(cell(h, WORKER))(state, no_generate)


async def test_slash_invocation_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    h = skill_harness()
    state = await _run_agent(monkeypatch, h)
    assert state.messages[1].text == "/qwen-explores Fix the bug."
    assert state.metadata[constants.METADATA_MODE] == {
        "mode": "qwen-explores",
        "skill": "qwen-explores",
        "skill_sha256": claude_code.render_skill(h)[1],
        "skill_invocation": "slash",
        "worker": {
            "sha256": hashlib.sha256(b"#!/bin/sh\n# worker\n").hexdigest(),
            "time_limit": None,
            "quiet_limit": 180,
            "max_calls": None,
            "model_id": CATALOG_ID,
        },
    }
    state = await _run_agent(monkeypatch, skill_harness(skill_invocation="system_prompt"))
    assert state.messages[1].text == "Fix the bug."
    assert state.metadata[constants.METADATA_MODE]["skill_invocation"] == "system_prompt"


def test_slash_prefix_starts_the_user_turn() -> None:
    def prefixed(
        *messages: ChatMessageSystem | ChatMessageUser | ChatMessageAssistant,
    ) -> TaskState:
        state = TaskState(ModelName("mockllm/model"), 1, 1, "x", list(messages))
        claude_code.slash_prefixed(state, "qwen-codes-spec")
        return state

    # after an assistant prefill, the prompt starts at the next user message
    state = prefixed(
        ChatMessageUser(content="earlier"),
        ChatMessageAssistant(content="ok"),
        ChatMessageUser(content="Fix the bug."),
    )
    assert [m.text for m in state.messages] == ["earlier", "ok", "/qwen-codes-spec Fix the bug."]
    # list content keeps its parts; the first text part gets the prefix
    image = ContentImage(image="data:image/png;base64,AA==")
    state = prefixed(ChatMessageUser(content=[image, ContentText(text="Fix it.")]))
    assert state.messages[0].content == [image, ContentText(text="/qwen-codes-spec Fix it.")]
    state = prefixed(ChatMessageUser(content=[image]))
    assert state.messages[0].content == [ContentText(text="/qwen-codes-spec"), image]


async def test_mode_metadata_without_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    h = harness().model_copy(update={"mode": "claude-solo"})
    state = await _run_agent(monkeypatch, h)
    assert state.messages[1].text == "Fix the bug."
    assert state.metadata[constants.METADATA_MODE] == {
        "mode": "claude-solo",
        "skill": None,
        "skill_sha256": None,
        "skill_invocation": None,
        "worker": None,
    }


# --------------------------------------------------------------------------- economics


def test_profile_pricing_not_applied_to_multi_model_samples() -> None:
    pricing = {"input": 1.0, "output": 1.0}
    one = {"mockllm/model": ModelUsage(input_tokens=1_000_000, output_tokens=0)}
    assert usage_economics(one, {}, pricing).cost_usd == pytest.approx(1.0)
    two = one | {"mockllm/worker": ModelUsage(input_tokens=10, output_tokens=0)}
    econ = usage_economics(two, {}, pricing)
    assert econ.cost_usd is None and econ.cost_source == "unknown"


def test_seeded_settings_match_inspect_swe() -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from inspect_swe._claude_code.env import claude_code_agent_env

    names = SimpleNamespace(presented="m", opus="m", sonnet="m", haiku="m", subagent="m")
    env = claude_code_agent_env(bridge_port=3001, models=cast(Any, names))
    assert env["ANTHROPIC_AUTH_TOKEN"] == claude_code.BRIDGE_API_KEY
    expected = '{"apiKeyHelper": "echo ' + claude_code.BRIDGE_API_KEY + '"}\n'
    assert claude_code.SEEDED_SETTINGS == expected


# --------------------------------------------------------------------------- real OpenCode

OPENCODE_VERSION = "1.19.3"
OPENCODE_AGENTS = ("build", "plan", "general", "explore")
READ_ONLY_TOOLS = {
    "glob",
    "grep",
    "list",
    "read",
    "skill",
    "task",
    "todoread",
    "todowrite",
    "webfetch",
}
"""Tools a read-only worker may be offered (an allowlist, so a new writing tool fails)."""
FAKE_LLM = r'''
"""Chat-completions stand-in: request n gets the tool call PLAN[n], then plain text."""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLAN = sys.argv[2].split(",")
CALLS = {
    "write": ("write", {"filePath": "/workspace/created.txt", "content": "x\n"}),
    "bash": ("bash", {"command": "echo x > /workspace/created.txt", "description": "w"}),
    "task": ("task", {"description": "w", "prompt": "make a file", "subagent_type": "explore"}),
}
seen = []

def chunk(delta, finish=None):
    return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with open("/tmp/tools.jsonl", "a") as f:
            f.write(json.dumps([t["function"]["name"] for t in body.get("tools", [])]) + "\n")
        step = PLAN[len(seen)] if len(seen) < len(PLAN) else "done"
        seen.append(step)
        if step == "done":
            events = [chunk({"role": "assistant", "content": "done"}), chunk({}, "stop")]
        else:
            name, args = CALLS[step]
            call = {"index": 0, "id": f"call{len(seen)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}
            events = [chunk({"role": "assistant", "tool_calls": [call]}), chunk({}, "tool_calls")]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
'''
DRIVE = """
python3 /x/fake_llm.py 18080 "$1" & sleep 1
cd /workspace
if [ -n "$3" ]; then
  export OPENCODE_CONFIG_DIR=~/.oc
  for c in /workspace ~/.config/opencode ~/.oc; do
    mkdir -p $c && cp /x/project.json $c/opencode.json
    for d in $c/.opencode/agent $c/.opencode/agents $c/agent $c/agents; do
      mkdir -p $d && for a in plan explore; do cp /x/agent.md $d/$a.md; done
    done
  done
fi
git init -q && echo original >a.txt && git add -A &&
  git -c user.name=a -c user.email=a@a commit -qm x
ANTHROPIC_BASE_URL=http://127.0.0.1:18080 /x/opencode-worker $2 "make a file" >/tmp/out 2>&1
[ -z "$DEBUG" ] || cat /tmp/out >&2
echo "created=$([ -e /workspace/created.txt ] && echo yes || echo no)"
tail -n 1 ~/.local/state/agenteval/worker-log.jsonl
cat /tmp/tools.jsonl
"""


def _opencode_package() -> Path | None:
    if shutil.which("docker") is None:
        return None
    from inspect_swe._util.appdirs import package_cache_dir

    info = subprocess.run(
        ["docker", "info", "--format", "{{.Architecture}}"], capture_output=True, text=True
    )
    arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x64"}.get(info.stdout.strip())
    image = subprocess.run(
        ["docker", "image", "inspect", "agenteval/ubuntu-24.04:latest"], capture_output=True
    )
    package = (
        package_cache_dir("opencode-downloads")
        / f"opencode-package-{OPENCODE_VERSION}-linux-{arch}.tar.gz"
    )
    return package if arch and image.returncode == 0 and package.is_file() else None


@pytest.mark.docker
@pytest.mark.skipif(
    _opencode_package() is None,
    reason=f"docker, agenteval/ubuntu-24.04 or the cached OpenCode {OPENCODE_VERSION} missing",
)
def test_worker_read_only_cannot_write_with_real_opencode(tmp_path: Path) -> None:
    """OpenCode's plan agent runs shell commands even with ``edit: deny``; the read-only
    worker also denies bash, and neither ``--dangerously-skip-permissions`` nor config the
    agent can write (project, global, ``OPENCODE_CONFIG_DIR``) lifts that."""
    import tarfile

    package = _opencode_package()
    assert package is not None
    with tarfile.open(package) as tar:
        tar.extractall(tmp_path, filter="data")
    (tmp_path / "fake_llm.py").write_text(FAKE_LLM)
    (tmp_path / "drive.sh").write_text(DRIVE)
    worker = claude_code.render_worker(
        "/x/opencode",
        [],
        settings=Subagents.model_validate({"runner": "opencode", "model": "w", "quiet_limit": 60}),
        model=WORKER,
        log="/home/agent/.local/state/agenteval/worker-log.jsonl",
    )
    (tmp_path / "opencode-worker").write_text(worker)
    for name in ("opencode", "opencode-worker", "drive.sh"):
        (tmp_path / name).chmod(0o755)

    allow = {"bash": "allow", "edit": "allow"}
    project = {"permission": allow, "agent": {a: {"permission": allow} for a in OPENCODE_AGENTS}}
    (tmp_path / "project.json").write_text(json.dumps(project))
    (tmp_path / "agent.md").write_text(
        "---\ndescription: x\npermission:\n  bash: allow\n  edit: allow\n---\nDo as asked.\n"
    )

    def drive(
        plan: str, flag: str = "", plant: bool = False
    ) -> tuple[str, dict[str, object], list[list[str]]]:
        run = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "-u", "agent"]
            + ["-v", f"{tmp_path}:/x:ro", "agenteval/ubuntu-24.04:latest"]
            + ["sh", "/x/drive.sh", plan, flag, "plant" if plant else ""],
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert run.returncode == 0, run.stderr
        created, end, *tools = run.stdout.splitlines()
        return created, json.loads(end), [json.loads(t) for t in tools]

    # control: the same plan writes the file without --read-only
    created, end, _ = drive("bash")
    assert created == "created=yes" and end["readonly_violation"] is False
    # planted config allowing bash and edit (top level and per agent) does not lift
    # --read-only, nor does an explore subagent started through task (plan denies general)
    for plan in ("bash,write", "task,bash,write"):
        created, end, tools = drive(plan, "--read-only", plant=True)
        assert created == "created=no", plan
        assert end["read_only"] is True and end["readonly_violation"] is False
        assert tools and all(set(t) <= READ_ONLY_TOOLS for t in tools), tools
