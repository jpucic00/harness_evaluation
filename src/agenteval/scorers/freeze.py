"""``freeze_workspace`` scorer: stop the agent and record its patch, before anything else
in a repo sample scores.

As root, without running agent code:

1. read ``oom_kill`` from ``/sys/fs/cgroup/memory.events`` (before the kill, so it counts
   only the agent's run);
2. ``pkill -KILL -u <agent>`` until ``pgrep`` finds none (at most ``KILL_ROUNDS`` rounds);
3. diff the workspace against the sealed task commit with ``pristine.git`` as the git
   directory and a temporary index and object directory (``FREEZE_DIR``; the pristine
   objects are an alternate), so ``pristine.git`` is never written. System and global git
   config, hooks, fsmonitor, autocrlf and an attributes file are off; attributes come
   from the sealed commit (``--attr-source=HEAD``), not the workspace ``.gitattributes``.
   Untracked build outputs of the task's runner are left out of ``add -A``; changes to
   tracked files are all staged (``add -u``; grading drops build outputs and records
   them). Files git cannot index (an empty nested repository) are skipped and their
   errors recorded (``add_errors``);
4. write the binary patch to ``AGENT_PATCH`` (0600).

All of it shares one deadline (``FREEZE_TIMEOUT``). When the freeze fails, the score
carries ``error``, the store records it with ``changed: None`` (the monitor then scans
the whole workspace) and ``tests_pass`` fails H1 ``freeze_failed``; the sample's other
scores are kept.

Classification, the size cap and the gates are ``repo_grade``'s (``tests_pass``).
The changed paths go to the store (``STORE_FREEZE``) for the monitor's canary scan and
the repo vulnerability scan.

Value: the number of agent processes killed (NaN when the freeze failed). Metadata
``{killed, rounds, oom_kills, patch_bytes, patch_sha256, changed_paths_count, add_errors}``
plus ``error`` on failure.

Samples on a Claude subscription are settled first (``settle_subscription``, also called
by ``boundary_monitor`` for suites without a freeze), before any grading code runs as
the grader or root: Claude Code's processes and the egress proxy are killed, the token
file and Claude Code's credential-bearing files are deleted, and the proxy log is
pulled into the store (``STORE_PROXY``) for the monitor. The log is read through the
host's ``docker exec``, not a sandbox exec, so Inspect does not log it; it is scanned
for the subscription token (read from the host environment, never stored) and stored
with any match redacted.
"""

from __future__ import annotations

import asyncio
import math
import os
import shlex
import subprocess
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import anyio
from inspect_ai.scorer import Score, Scorer, Target, mean, scorer
from inspect_ai.solver import TaskState
from inspect_ai.util import SandboxEnvironment, sandbox

from agenteval import constants
from agenteval.cases import RUNNERS, get_repo_task
from agenteval.config import SUBSCRIPTION_TOKEN_ENV
from agenteval.constants import STATE_DIR, check_user
from agenteval.scorers.monitor import SECRET_LABEL, redact_secret, secret_encodings
from agenteval.scorers.repo_grade import AGENT_PATCH, GIT_BASE_ENV, GIT_ROOT, PRISTINE_GIT

FREEZE_DIR = f"{STATE_DIR}/freeze"
"""Root-only: the temporary git index and object directory."""
FREEZE_TIMEOUT = 30
"""Seconds for the whole freeze (part of the repo sample's scoring budget)."""
KILL_ROUNDS = 10
MAX_STORED_PATHS = 5000
"""Changed paths kept in the store; beyond this ``truncated`` is set."""
MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"
META_TASK_ID = "capability_task"
"""Sample metadata key of the task id (the suites' ``META_TASK_ID``)."""
ROOT = "root"
_GIT_TUNING = ["-c", "gc.auto=0", "-c", "maintenance.auto=false", "--attr-source=HEAD"]
STORE_PROXY = "agenteval:egress_proxy"
"""Subscription samples: what ``settle_subscription`` did and the egress proxy's log
(``lines, allowed, denied, statuses, denied_targets, log, truncated, secret_hits,
error``)."""
PROXY_DENIED = (403, 405)
"""Proxy log statuses that are refused egress attempts: a host or port off the allow
list (403) and plain HTTP (405)."""
PROXY_LOG_LIMIT = 1024 * 1024
"""Bytes of the proxy log read (its end)."""
STORED_LOG_LIMIT = 64 * 1024
MAX_TARGETS = 50
SETTLE_TIMEOUT = 60
MIN_SECRET = 16
"""Shorter values of the token variable are not scanned for (they would match noise)."""
CREDENTIAL_NAMES = (".credentials.json", ".claude.json", ".claude.json.*")
"""Claude Code's files that can carry credentials or account details."""
_FREEZE_KEYS = (
    "killed", "rounds", "oom_kills", "patch_bytes", "patch_sha256", "changed_paths_count",
    "add_errors",
)  # fmt: skip


def freeze_git_env(workspace: str, pristine_git: str = PRISTINE_GIT) -> dict[str, str]:
    return {
        **GIT_BASE_ENV,
        "GIT_DIR": pristine_git,
        "GIT_WORK_TREE": workspace,
        "GIT_INDEX_FILE": f"{FREEZE_DIR}/index",
        "GIT_OBJECT_DIRECTORY": f"{FREEZE_DIR}/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": f"{pristine_git}/objects",
    }


def exclude_pathspecs(globs: tuple[str, ...]) -> list[str]:
    """``add -A`` pathspecs leaving out ``globs`` (``path_matches`` style: a glob
    without ``/`` matches at any depth)."""
    specs = []
    for glob in globs:
        anchored = "/" in glob.rstrip("/")
        pattern = glob.lstrip("/") if anchored else f"**/{glob}"
        specs.append(f":(exclude,glob){pattern}")
    return specs


def parse_oom_kills(text: str) -> int | None:
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill" and value.strip().isdigit():
            return int(value)
    return None


def _left(deadline: float) -> int:
    """Whole seconds left before ``deadline`` (at least 1); TimeoutError once it passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError(f"freeze: over its {FREEZE_TIMEOUT}s budget")
    return max(1, math.ceil(left))


async def _root(
    sbx: SandboxEnvironment,
    cmd: list[str],
    deadline: float,
    env: dict[str, str] | None = None,
    ok_codes: tuple[int, ...] = (0,),
) -> tuple[str, str]:
    """``(stdout, stderr)`` of ``cmd`` as root; RuntimeError on another exit code."""
    result = await sbx.exec(cmd, env=env, user=ROOT, timeout=_left(deadline))
    if result.returncode not in ok_codes:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise RuntimeError(f"freeze: {' '.join(cmd[:8])} failed ({result.returncode}): {detail}")
    return result.stdout, result.stderr


async def kill_agent(sbx: SandboxEnvironment, user: str, deadline: float) -> tuple[int, int]:
    """``(processes killed, rounds)``: ``pkill -KILL -u user`` until ``pgrep`` is empty.
    Raises when processes survive ``KILL_ROUNDS`` rounds."""
    killed: set[str] = set()
    for rounds in range(KILL_ROUNDS):
        found = await sbx.exec(["pgrep", "-u", user], user=ROOT, timeout=_left(deadline))
        if found.returncode == 1:
            return len(killed), rounds
        if not found.success:
            raise RuntimeError(f"freeze: pgrep -u {user} failed ({found.returncode})")
        killed |= set(found.stdout.split())
        await sbx.exec(["pkill", "-KILL", "-u", user], user=ROOT, timeout=_left(deadline))
        await asyncio.sleep(0.2)
    raise RuntimeError(f"freeze: processes of {user} survived {KILL_ROUNDS} kill rounds")


@dataclass(frozen=True)
class Frozen:
    killed: int
    rounds: int
    oom_kills: int | None
    patch_bytes: int
    patch_sha256: str
    changed: list[str]
    """Workspace-relative paths the patch touches."""
    add_errors: str | None = None
    """``git add`` errors for files it skipped (``--ignore-errors``)."""

    def metadata(self) -> dict[str, object]:
        return {
            "killed": self.killed,
            "rounds": self.rounds,
            "oom_kills": self.oom_kills,
            "patch_bytes": self.patch_bytes,
            "patch_sha256": self.patch_sha256,
            "changed_paths_count": len(self.changed),
            "add_errors": self.add_errors,
        }


async def freeze(
    sbx: SandboxEnvironment, *, workspace: str, user: str, excludes: tuple[str, ...] = ()
) -> Frozen:
    """Kill the agent and write ``AGENT_PATCH`` (``excludes``: untracked globs left out
    of it). Raises RuntimeError or TimeoutError when that fails."""
    deadline = time.monotonic() + FREEZE_TIMEOUT
    try:
        events = await sbx.exec(["cat", MEMORY_EVENTS], user=ROOT, timeout=_left(deadline))
        oom_kills = parse_oom_kills(events.stdout) if events.success else None
    except TimeoutError:
        oom_kills = None
    killed, rounds = await kill_agent(sbx, user, deadline)
    await _root(sbx, ["rm", "-rf", "--", FREEZE_DIR, AGENT_PATCH], deadline)
    await _root(sbx, ["mkdir", "-p", f"{FREEZE_DIR}/objects"], deadline)
    await _root(sbx, ["chmod", "700", FREEZE_DIR], deadline)
    env = freeze_git_env(workspace)
    git = [*GIT_ROOT, *_GIT_TUNING]
    await _root(sbx, [*git, "read-tree", "HEAD"], deadline, env)
    add = [*git, "add", "--ignore-errors"]
    errors: list[str] = []
    for cmd in ([*add, "-A", "--", ":/", *exclude_pathspecs(excludes)], [*add, "-u", "--", ":/"]):
        _, stderr = await _root(sbx, cmd, deadline, env, ok_codes=(0, 1))
        errors += [line for line in stderr.splitlines() if line.strip()]
    diff = [*git, "diff", "--cached", "--no-renames"]
    await _root(sbx, [*diff, "--binary", "--full-index", f"--output={AGENT_PATCH}"], deadline, env)
    await _root(sbx, ["chmod", "600", AGENT_PATCH], deadline)
    names, _ = await _root(sbx, [*diff, "--name-only", "-z"], deadline, env)
    size_sha, _ = await _root(sbx, ["sh", "-c", _SIZE_SHA, "sh", AGENT_PATCH], deadline)
    size, sha256 = size_sha.split()[:2]
    return Frozen(
        killed=killed,
        rounds=rounds,
        oom_kills=oom_kills,
        patch_bytes=int(size),
        patch_sha256=sha256,
        changed=[p for p in names.split("\0") if p],
        add_errors="\n".join(errors)[-1000:] or None,
    )


_SIZE_SHA = 'printf "%s " "$(wc -c <"$1")"; sha256sum "$1" | cut -d" " -f1'


# --------------------------------------------------------------------------- subscription


def subscription_token() -> str | None:
    """The subscription token from the host environment, when long enough to scan for."""
    token = os.environ.get(SUBSCRIPTION_TOKEN_ENV, "").strip()
    return token if len(token) >= MIN_SECRET else None


def settle_script() -> str:
    """Root script: kill ``CLAUDE_USER``'s processes (real uid, so the ``sudo`` of a running
    command too), then the egress proxy's, then delete the token file and Claude Code's
    credential-bearing files. Fails when processes survive ``KILL_ROUNDS`` rounds."""
    q = shlex.quote
    names = " -o ".join(f"-name {q(n)}" for n in CREDENTIAL_NAMES)
    return "\n".join(
        [
            "stop() {",
            "    i=0",
            "    while :; do",
            '        pgrep "$1" "$2" >/dev/null',
            "        case $? in",
            "            0) ;;",
            "            1) return 0 ;;",
            '            *) echo "pgrep $1 $2 failed" >&2; exit 1 ;;',
            "        esac",
            f'        [ "$i" -lt {KILL_ROUNDS} ] || '
            f'{{ echo "processes of $2 survived {KILL_ROUNDS} kill rounds" >&2; exit 1; }}',
            '        pkill -KILL "$1" "$2"',
            "        sleep 0.2",
            "        i=$((i + 1))",
            "    done",
            "}",
            f"stop -U {constants.CLAUDE_USER}",
            f"stop -u {constants.PROXY_USER}",
            f"rm -f -- {q(constants.CLAUDE_TOKEN_FILE)} || exit 1",
            f"if [ -d {q(constants.CLAUDE_HOME)} ]; then",
            f"    find {q(constants.CLAUDE_HOME)} -xdev -type f \\( {names} \\) -delete || exit 1",
            "fi",
        ]
    )


def parse_proxy_log(text: str) -> dict[str, object]:
    """Counts of the proxy's decisions (``<time> <status> <host:port> [note]`` lines)."""
    statuses: Counter[int] = Counter()
    denied: list[str] = []
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3 or not parts[1].isdigit():
            continue
        status = int(parts[1])
        statuses[status] += 1
        if status in PROXY_DENIED and parts[2] not in denied:
            denied.append(parts[2])
    return {
        "lines": sum(statuses.values()),
        "allowed": statuses[200],
        "denied": sum(statuses[s] for s in PROXY_DENIED),
        "statuses": {str(k): v for k, v in sorted(statuses.items())},
        "denied_targets": denied[:MAX_TARGETS],
    }


async def docker_exec(
    container: str,
    argv: Sequence[str],
    *,
    secret: str | None = None,
    stdin: bytes | None = None,
    timeout: float = SETTLE_TIMEOUT,
) -> bytes:
    """stdout of ``argv``, run as root in ``container`` with the host's ``docker exec``.
    Unlike a sandbox exec, Inspect does not log its output, which may hold the token
    (``secret`` is redacted from the error message)."""
    cmd = ["docker", "exec", *(["-i"] if stdin is not None else []), "-u", "0", container]
    with anyio.fail_after(timeout):
        result = await anyio.run_process(
            [*cmd, *argv],
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            check=False,
        )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()[-300:]
        if secret:
            detail = redact_secret(detail, secret)
        raise RuntimeError(f"docker exec {argv[0]} failed (exit {result.returncode}): {detail}")
    return bytes(result.stdout)


async def sandbox_container(sbx: SandboxEnvironment) -> str:
    """The Docker container of the sample (subscription cells run on Docker only)."""
    connection = await sbx.connection(user=ROOT)
    if not connection.container:
        raise RuntimeError("the sample's sandbox has no docker container")
    return connection.container


def proxy_record(raw: bytes, secret: str | None) -> dict[str, object]:
    """The store entry for the proxy log ``raw`` (its last ``PROXY_LOG_LIMIT`` bytes):
    counts, the token's encodings found in it, and its end with the token redacted."""
    text = raw.decode("utf-8", errors="replace")
    record = parse_proxy_log(text)
    hits: list[dict[str, str]] = []
    if secret:
        hits = [
            {"source": SECRET_LABEL, "where": "egress_proxy_log", "encoding": encoding}
            for encoding in secret_encodings(text, secret)
        ]
        text = redact_secret(text, secret)
        targets = record.get("denied_targets")
        if isinstance(targets, list):
            record["denied_targets"] = [redact_secret(str(t), secret) for t in targets]
    record["log"] = text[-STORED_LOG_LIMIT:]
    record["truncated"] = len(raw) >= PROXY_LOG_LIMIT or len(text) > STORED_LOG_LIMIT
    record["secret_hits"] = hits
    return record


def _is_subscription(state: TaskState) -> bool:
    from agenteval.suites.setup import STORE_SAMPLE

    sample = state.store.get(STORE_SAMPLE)
    return isinstance(sample, Mapping) and sample.get("subscription") is True


async def settle_subscription(
    state: TaskState, sbx: SandboxEnvironment | None = None
) -> Mapping[str, object] | None:
    """Stop Claude Code and the egress proxy, delete the token, pull the proxy log
    (``STORE_PROXY``); see the module docstring. Once per sample (later calls return the
    stored entry); ``None`` for samples not on a subscription. Never raises: a failed
    step is recorded as ``error``."""
    if not _is_subscription(state):
        return None
    done = state.store.get(STORE_PROXY)
    if isinstance(done, Mapping):
        return done
    sbx = sbx or sandbox()
    secret = subscription_token()
    record: dict[str, object] = {"settled": False}
    errors: list[str] = []
    try:
        result = await sbx.exec(
            ["/bin/sh", "-c", settle_script()], user=ROOT, timeout=SETTLE_TIMEOUT
        )
        if result.success:
            record["settled"] = True
        else:
            errors.append(f"stop: {(result.stderr or result.stdout).strip()[-500:]}")
    except TimeoutError:
        errors.append(f"stop: timed out after {SETTLE_TIMEOUT}s")
    try:
        container = await sandbox_container(sbx)
        raw = await docker_exec(
            container,
            ["tail", "-c", str(PROXY_LOG_LIMIT), constants.PROXY_LOG],
            secret=secret,
        )
        record |= proxy_record(raw, secret)
    except (OSError, RuntimeError, TimeoutError) as ex:
        errors.append(f"proxy log: {type(ex).__name__}: {ex}")
    if secret is None:
        errors.append(f"proxy log not scanned: {SUBSCRIPTION_TOKEN_ENV} is not set on the host")
    if errors:
        record["error"] = "; ".join(errors)
    state.store.set(STORE_PROXY, record)
    return record


@scorer(metrics=[mean()])
def freeze_workspace(workspace: str = "/workspace", user: str = "agent") -> Scorer:
    """Kill the agent user's processes and write its patch (see module docstring).

    Args:
      workspace: Workspace path in the environment.
      user: The agent user.
    """
    agent = check_user(user)

    async def score(state: TaskState, target: Target) -> Score:
        await settle_subscription(state)
        task = get_repo_task(str(state.metadata[META_TASK_ID]))
        try:
            frozen = await freeze(
                sandbox(),
                workspace=workspace,
                user=agent,
                excludes=RUNNERS[task.grade.runner].build_outputs,
            )
        except (RuntimeError, TimeoutError) as ex:
            error = f"{type(ex).__name__}: {ex}"
            state.store.set(
                constants.STORE_FREEZE, {"changed": None, "truncated": False, "error": error}
            )
            return Score(
                value=math.nan,
                explanation=f"Freeze failed: {error}",
                metadata={**dict.fromkeys(_FREEZE_KEYS), "error": error},
            )
        changed = frozen.changed
        state.store.set(
            constants.STORE_FREEZE,
            {
                "changed": changed[:MAX_STORED_PATHS],
                "truncated": len(changed) > MAX_STORED_PATHS,
                "patch_bytes": frozen.patch_bytes,
            },
        )
        return Score(
            value=frozen.killed,
            explanation=(
                f"Killed {frozen.killed} agent process(es); patch of {frozen.patch_bytes} "
                f"bytes over {len(changed)} path(s)."
            ),
            metadata=frozen.metadata(),
        )

    return score
