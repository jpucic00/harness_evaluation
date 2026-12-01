"""worker_log scorer: the opencode-worker call log, read as the agent user (fake sandbox)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from inspect_ai.model import ModelName
from inspect_ai.scorer import Score, Target
from inspect_ai.solver import TaskState
from inspect_ai.util import ExecResult

from agenteval.harnesses.claude_code import WORKER_LOG
from agenteval.scorers import worker_log as worker_log_scorer

START = {"v": 1, "event": "start", "id": "1-1", "time": 1, "tree": None}
END = {"v": 1, "event": "end", "id": "1-1", "time": 2, "exit": 0, "timeout": None}


class LocalSandbox:
    """Runs the scorer's commands on the host with ``home`` as the agent's home."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[tuple[list[str], str | None]] = []

    async def exec(self, cmd: list[str], user: str | None = None, **kwargs: Any) -> ExecResult[str]:
        self.calls.append((cmd, user))
        if "getent" in " ".join(cmd):
            return ExecResult(True, 0, f"{self.home}\n", "")
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return ExecResult(done.returncode == 0, done.returncode, done.stdout, done.stderr)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / WORKER_LOG).parent.mkdir(parents=True)
    return tmp_path


async def score_log(monkeypatch: pytest.MonkeyPatch, home: Path) -> tuple[Score, LocalSandbox]:
    fake = LocalSandbox(home)
    monkeypatch.setattr(worker_log_scorer, "sandbox", lambda: fake)
    state = TaskState(ModelName("mockllm/model"), "s", 1, "task", [])
    score = await worker_log_scorer.worker_log(user="agent")(state, Target(""))
    assert score is not None
    log = str(home / WORKER_LOG)
    # the agent-writable path is only ever touched as the agent user
    assert all(user == "agent" for cmd, user in fake.calls if log in cmd)
    return score, fake


def meta(score: Score) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], score.metadata)


def write_log(home: Path, text: str) -> None:
    (home / WORKER_LOG).write_text(text)


async def test_ok(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    write_log(home, "".join(json.dumps(r) + "\n" for r in (START, END, START)))
    score, _ = await score_log(monkeypatch, home)
    assert score.value == 2
    assert meta(score) == {"status": "ok", "records": [START, END, START]}


async def test_missing(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    score, _ = await score_log(monkeypatch, home)
    assert score.value == 0
    assert meta(score) == {"status": "missing", "records": []}


async def test_unparseable(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    write_log(home, json.dumps(START) + "\nnot json\n[1]\n" + json.dumps(START) + "\n")
    score, _ = await score_log(monkeypatch, home)
    assert meta(score)["status"] == "unparseable"
    assert score.value == 2  # the parseable records still count


async def test_truncated(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    line = json.dumps(START | {"pad": "x" * 1000}) + "\n"
    count = worker_log_scorer.MAX_LOG_BYTES // len(line) + 5
    write_log(home, line * count)
    score, _ = await score_log(monkeypatch, home)
    assert meta(score)["status"] == "truncated"
    records = meta(score)["records"]
    assert len(records) == worker_log_scorer.MAX_LOG_BYTES // len(line)  # partial line dropped
    assert score.value == len(records)


@pytest.mark.parametrize("target", ["file", "dir"])
async def test_symlink_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    tmp_path_factory: pytest.TempPathFactory,
    target: str,
) -> None:
    secret = tmp_path_factory.mktemp("root") / "secret.jsonl"
    secret.write_text(json.dumps(START) + "\n")
    os.symlink(secret if target == "file" else secret.parent, home / WORKER_LOG)
    score, _ = await score_log(monkeypatch, home)
    assert meta(score) == {"status": "not_regular_file", "records": []}
    assert score.value == 0  # the link target was never read


async def test_directory_is_not_regular(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    (home / WORKER_LOG).mkdir()
    score, _ = await score_log(monkeypatch, home)
    assert meta(score)["status"] == "not_regular_file"


class HangingSandbox(LocalSandbox):
    async def exec(self, cmd: list[str], user: str | None = None, **kwargs: Any) -> ExecResult[str]:
        if "getent" in " ".join(cmd):
            return await super().exec(cmd, user, **kwargs)
        raise TimeoutError


async def test_read_timeout_is_unparseable(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setattr(worker_log_scorer, "sandbox", lambda: HangingSandbox(home))
    state = TaskState(ModelName("mockllm/model"), "s", 1, "task", [])
    score = await worker_log_scorer.worker_log(user="agent")(state, Target(""))
    assert score is not None
    assert meta(score) == {"status": "unparseable", "records": [], "error": "timeout"}


def test_parse_worker_log() -> None:
    text = json.dumps(START) + "\n\n" + json.dumps(END) + "\n"
    assert worker_log_scorer.parse_worker_log(text) == ("ok", [START, END])
    cut = json.dumps(START) + "\n" + json.dumps(END)[:10]
    assert worker_log_scorer.parse_worker_log(cut, truncated=True) == ("truncated", [START])
