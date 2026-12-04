"""The ``claude-cli/`` model provider, against a fake ``claude`` (AGENTEVAL_CLAUDE_BIN)."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)

import agenteval.providers.claude_cli as claude_cli
from agenteval import subscription_token
from agenteval.providers.claude_cli import ClaudeCliAPI, ClaudeCliError

TOKEN = "sk-ant-oat01-FAKE-claude-cli-test-token"

FAKE_CLAUDE = r"""#!{python}
import json, os, sys, time
here = {here!r}
mode = json.load(open(os.path.join(here, "mode.json")))
fd = int(os.environ["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"])
token = os.read(fd, 4096).decode()
record = {{
    "argv": sys.argv[1:],
    "env": sorted(os.environ),
    "token_ok": token == mode["token"],
    "token_in_env": any(mode["token"] in v for v in os.environ.values()),
    "cwd_empty": os.listdir(os.getcwd()) == [],
    "cwd": os.getcwd(),
    "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
    "config_dir_exists": os.path.isdir(os.environ.get("CLAUDE_CONFIG_DIR", "")),
    "prompt": sys.stdin.read(),
}}
json.dump(record, open(os.path.join(here, "record.json"), "w"))
time.sleep(mode.get("sleep", 0))
sys.stderr.write(mode.get("stderr", "").replace("TOKEN", token))
print(json.dumps(mode["result"]))
sys.exit(mode.get("exit", 0))
"""

OK_RESULT: dict[str, Any] = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "The limit is 50.",
    "session_id": "s-1",
    "usage": {"input_tokens": 1, "output_tokens": 1},
    "modelUsage": {
        "claude-haiku-5-5": {
            "inputTokens": 120,
            "outputTokens": 30,
            "cacheReadInputTokens": 1000,
            "cacheCreationInputTokens": 200,
            "costUSD": 0.001,
        }
    },
}


@pytest.fixture(autouse=True)
def _no_halt() -> Iterator[None]:
    subscription_token.reset_halt()
    yield
    subscription_token.reset_halt()


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    here = tmp_path / "fake"
    here.mkdir()
    script = here / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable, here=str(here)))
    script.chmod(0o755)
    monkeypatch.setenv("AGENTEVAL_CLAUDE_BIN", str(script))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-FAKE-host-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-FAKE")
    monkeypatch.setenv("CLAUDECODE", "1")
    set_mode(here, OK_RESULT)
    return here


def set_mode(here: Path, result: dict[str, Any], **extra: object) -> None:
    (here / "mode.json").write_text(json.dumps({"token": TOKEN, "result": result, **extra}))


def record(here: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((here / "record.json").read_text())
    return data


async def test_generate_runs_claude_with_an_isolated_environment(fake_claude: Path) -> None:
    model = get_model("claude-cli/claude-haiku-5-5")
    output = await model.generate(
        [
            ChatMessageSystem(content="You are the developer."),
            ChatMessageUser(content="What is the limit?"),
            ChatMessageAssistant(content="Which one?"),
            ChatMessageUser(content="The page size limit."),
        ],
        config=GenerateConfig(max_tokens=100),
    )
    assert output.completion == "The limit is 50."
    assert output.usage is not None
    usage = output.usage
    assert (usage.input_tokens, usage.output_tokens) == (120, 30)
    assert (usage.input_tokens_cache_read, usage.input_tokens_cache_write) == (1000, 200)
    assert usage.total_tokens == 1350

    seen = record(fake_claude)
    assert seen["argv"] == [
        "-p",
        "--model",
        "claude-haiku-5-5",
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
        "You are the developer.",
    ]
    assert seen["token_ok"] and not seen["token_in_env"]
    env = set(seen["env"])
    assert not any(k.startswith("ANTHROPIC_") for k in env)
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY", "CLAUDECODE"} & env
    assert {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"} <= env
    assert "CLAUDE_CODE_MAX_RETRIES" in env and "PATH" in env
    assert seen["cwd_empty"] and seen["config_dir_exists"]
    assert seen["config_dir"] != seen["cwd"]
    assert not Path(seen["cwd"]).exists() and not Path(seen["config_dir"]).exists()
    prompt = seen["prompt"]
    assert "<user>\nWhat is the limit?\n</user>" in prompt
    assert "<assistant>\nWhich one?\n</assistant>" in prompt
    assert prompt.endswith("Reply to the user's next message:\n\nThe page size limit.")
    assert TOKEN not in prompt


async def test_single_message_gets_a_plain_prompt(fake_claude: Path) -> None:
    api = ClaudeCliAPI("claude-sonnet-5-5")
    await api.generate([ChatMessageUser(content="Grade this.")], [], "auto", GenerateConfig())
    seen = record(fake_claude)
    assert seen["prompt"] == "Grade this."
    assert seen["argv"][-1] == claude_cli.DEFAULT_SYSTEM_PROMPT


@pytest.mark.parametrize(
    ("result", "extra", "kind"),
    [
        (
            {"type": "result", "is_error": True, "result": "You've hit your limit · resets 3pm"},
            {"exit": 1},
            "rate_limited",
        ),
        (
            {"type": "result", "is_error": True, "result": "Not logged in · Please run /login"},
            {"exit": 1, "stderr": "bad token TOKEN\n"},
            "auth_error",
        ),
        (
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "terminal_reason": "api_error",
                "result": "API Error: 500 overloaded",
            },
            {"exit": 1},
            "api_error",
        ),
        ({"type": "system"}, {"stderr": "crashed TOKEN"}, "error"),
    ],
)
async def test_errors_are_classified_without_the_token(
    fake_claude: Path, result: dict[str, Any], extra: dict[str, object], kind: str
) -> None:
    set_mode(fake_claude, result, **extra)
    api = ClaudeCliAPI("claude-haiku-5-5")
    with pytest.raises(ClaudeCliError) as caught:
        await api.generate([ChatMessageUser(content="q")], [], "auto", GenerateConfig())
    assert caught.value.kind == kind
    assert TOKEN not in str(caught.value)
    assert api.should_retry(caught.value) is False
    # a plan limit or a refused login stops every later use of the subscription in the run
    latched = subscription_token.halted()
    assert (latched is not None) == (kind in ("rate_limited", "auth_error"))
    if latched is not None:
        (fake_claude / "record.json").unlink()
        set_mode(fake_claude, OK_RESULT)
        with pytest.raises(ClaudeCliError) as again:
            await api.generate([ChatMessageUser(content="q")], [], "auto", GenerateConfig())
        assert again.value.kind == "halted" and latched in str(again.value)
        assert not (fake_claude / "record.json").exists()  # claude -p was not run


async def test_timeout_kills_the_call(fake_claude: Path) -> None:
    set_mode(fake_claude, OK_RESULT, sleep=30)
    api = ClaudeCliAPI("claude-haiku-5-5", timeout=1)
    with pytest.raises(ClaudeCliError, match="did not answer within 1s"):
        await api.generate([ChatMessageUser(content="q")], [], "auto", GenerateConfig())


async def test_missing_token_or_binary(fake_claude: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api = ClaudeCliAPI("claude-haiku-5-5")
    messages = [ChatMessageUser(content="q")]
    monkeypatch.setenv("AGENTEVAL_CLAUDE_BIN", str(fake_claude / "no-such-claude"))
    with pytest.raises(ClaudeCliError, match="install Claude Code on the host"):
        await api.generate(messages, [], "auto", GenerateConfig())
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    with pytest.raises(ClaudeCliError, match="need CLAUDE_CODE_OAUTH_TOKEN") as caught:
        await api.generate(messages, [], "auto", GenerateConfig())
    assert caught.value.kind == "auth_error"
    assert not (fake_claude / "record.json").exists()


def test_render_prompt_needs_a_final_user_message() -> None:
    with pytest.raises(ValueError, match="ends with a user message"):
        claude_cli.render_prompt([ChatMessageAssistant(content="hi")])
    system, prompt = claude_cli.render_prompt(
        [
            ChatMessageSystem(content="a"),
            ChatMessageSystem(content="b"),
            ChatMessageUser(content="q"),
        ]
    )
    assert (system, prompt) == ("a\n\nb", "q")


def test_usage_falls_back_to_the_usage_field() -> None:
    usage = claude_cli.result_usage(
        {
            "usage": {
                "input_tokens": 5,
                "output_tokens": 7,
                "cache_read_input_tokens": 11,
                "cache_creation_input_tokens": 13,
            }
        }
    )
    assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (5, 7, 36)
    assert claude_cli.parse_result("noise\n" + json.dumps(OK_RESULT) + "\n") == OK_RESULT
    assert claude_cli.parse_result('{"type": "system"}') is None


def test_child_env_drops_credentials() -> None:
    env = claude_cli.claude_env(
        "/cfg",
        7,
        {
            "PATH": "/bin",
            "LC_ALL": "C",
            "ANTHROPIC_AUTH_TOKEN": "x",
            "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
            "GATEWAY_API_KEY": "y",
            "HTTPS_PROXY": "http://proxy:3128",
        },
    )
    assert env == {
        "PATH": "/bin",
        "LC_ALL": "C",
        "HTTPS_PROXY": "http://proxy:3128",
        "CLAUDE_CONFIG_DIR": "/cfg",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_RETRIES": "2",
        # the host's managed settings cannot set an endpoint or credential (2.1.292)
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR": "7",
    }


async def test_subscription_model_never_answers() -> None:
    model = get_model("subscription/claude-sonnet-5-5")
    with pytest.raises(RuntimeError, match="run by Claude Code in the environment"):
        await model.generate("hi")
