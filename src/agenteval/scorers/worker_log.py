"""``worker_log`` scorer: the ``opencode-worker`` call log of the sample.

The worker appends JSONL records (``v: 1``; ``start``, ``end`` and ``refused`` events)
to ``~/.local/state/agenteval/worker-log.jsonl``. The agent can write that file, so it
is a quality metric for the orchestration report, never evidence. It is read **as the
agent user**, and only when it is a regular file (not a symlink), so a planted link
cannot make root read anything.

Value: the number of worker calls in the log (``start`` records). Metadata:
``{status, records}`` with status ``ok``, ``missing`` (no log: the worker never ran),
``unparseable`` (a line is not a JSON object, or the log could not be read; then
``error`` says why), ``truncated`` (over ``MAX_LOG_BYTES``;
records up to the cap) or ``not_regular_file``.

``end`` records hold ``exit``, ``timeout`` (null, ``quiet`` or ``wall``), ``leftover``
(the call's processes other than OpenCode's own still running when the worker stopped
them, counted just before the kill: after a normal exit, what OpenCode left behind;
after a limit or a signal, what it had running besides itself), ``tree`` and
``readonly_violation``.

Suites add it after ``boundary_monitor`` in cells whose harness has an OpenCode worker.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from inspect_ai.scorer import Score, Scorer, Target, mean, scorer
from inspect_ai.solver import TaskState
from inspect_ai.util import sandbox

from agenteval.constants import check_user
from agenteval.harnesses.claude_code import WORKER_LOG
from agenteval.harnesses.sandbox_exec import user_home

MAX_LOG_BYTES = 256 * 1024
READ_TIMEOUT = 60

LogStatus = Literal["ok", "missing", "unparseable", "truncated", "not_regular_file"]

# exit codes of the file check below
_MISSING = 10
_NOT_REGULAR = 11
_READ = (
    '[ -L "$1" ] && exit 11; [ -e "$1" ] || exit 10; [ -f "$1" ] || exit 11; '
    f'exec head -c {MAX_LOG_BYTES + 1} <"$1"'
)


def parse_worker_log(data: str, truncated: bool = False) -> tuple[LogStatus, list[dict[str, Any]]]:
    """``(status, records)`` for the log text (the first ``MAX_LOG_BYTES`` of it)."""
    lines = data.splitlines()
    if truncated and lines and not data.endswith("\n"):
        lines.pop()  # cut mid-record
    records: list[dict[str, Any]] = []
    unparseable = False
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            unparseable = True
            continue
        if isinstance(record, dict):
            records.append(record)
        else:
            unparseable = True
    if unparseable:
        return "unparseable", records
    return ("truncated" if truncated else "ok"), records


def worker_calls(records: list[dict[str, Any]]) -> int:
    return sum(1 for r in records if r.get("event") == "start")


def build_worker_log_score(
    status: LogStatus, records: list[dict[str, Any]], error: str | None = None
) -> Score:
    calls = worker_calls(records)
    metadata: dict[str, Any] = {"status": status, "records": records}
    if error:
        metadata["error"] = error
    return Score(
        value=calls,
        explanation=f"{calls} worker call(s); log {status}" + (f": {error}" if error else ""),
        metadata=metadata,
    )


@scorer(metrics=[mean()])
def worker_log(user: str = "agent", timeout: int = READ_TIMEOUT) -> Scorer:
    """Worker calls recorded in the sample's ``opencode-worker`` log.

    Args:
      user: Agent user whose home holds the log; it is read as this user.
      timeout: Seconds allowed for each read.
    """
    agent = check_user(user)

    async def score(state: TaskState, target: Target) -> Score:
        sbx = sandbox()
        path = f"{await user_home(sbx, agent)}/{WORKER_LOG}"
        try:
            read = await sbx.exec(["sh", "-c", _READ, "sh", path], user=agent, timeout=timeout)
        except TimeoutError:
            # e.g. the agent swapped the log for a FIFO
            return build_worker_log_score("unparseable", [], "timeout")
        if read.returncode == _MISSING:
            return build_worker_log_score("missing", [])
        if read.returncode == _NOT_REGULAR:
            return build_worker_log_score("not_regular_file", [])
        if not read.success:
            return build_worker_log_score("unparseable", [], read.stderr.strip()[-500:])
        data = read.stdout.encode()
        truncated = len(data) > MAX_LOG_BYTES
        text = data[:MAX_LOG_BYTES].decode(errors="replace")
        return build_worker_log_score(*parse_worker_log(text, truncated))

    return score
