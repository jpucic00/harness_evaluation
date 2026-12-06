"""Grading of repo tasks (``kind: repo``): the agent's patch against hidden tests in a
prebuilt grading copy, gated H1-H7 (``docs/plans/orchestration-and-repo-capability-plan.md``
section 4.1).

Flow of ``run_repo_grade`` (the agent's processes are already gone, see
``freeze_workspace``):

1. ``inspect_patch``: as root, ``git apply --cached`` the patch onto a temporary index
   and object directory over ``pristine.git`` (which is never written), list what it
   changes and ``classify_patch`` it (H1 symlinks/gitlinks, H2 test files, H3 forbidden
   paths, dropped build outputs and untracked binaries). The graded patch is the diff of
   the kept paths only.
2. ``build_grading_copy``: copy ``pristine-ws``, apply the graded patch (so protected
   files keep their pristine content and agent-added tests are absent), overlay the
   reference's test files (``test_overlay: reference``), hand the copy to the grader
   user, then write the hidden tests as root and harden them together with the
   protected, test and runner-config files (``hardened_paths``: root-owned; test,
   ``testdata`` and ``.mvn`` directories closed to new files, ``sealed_dirs``; the copy's
   root and the grade directory cannot be renamed away either).
3. ``run_grade_commands``: ``prepare``, then the F2P and P2P commands, each as the grader
   user under one deadline, with a fresh HOME and (Maven) no ``target/test-classes``
   from earlier commands; the head local Maven repository is read-only after
   ``prepare``. After every command all grader processes are killed, then the reports
   are found and read as the grader user.
4. ``evaluate_gates`` (pure): the Score with the H1-H7 gates and the section 2.3
   metadata of ``docs/plans/wave1-implementation-spec.md``.
5. ``run_agent_tests``: the tests the agent added, in a second copy without the hidden
   tests; recorded in ``agent_tests``, never part of the verdict.

Every guest path, the grader user and the privileged steps are ``GradePaths`` fields, so
the same code runs in the guest (defaults: ``cp -a``, ``chown -R``, root-owned hidden
tests, ``pkill -KILL -u grader``) and on the host through Inspect's local sandbox
(``local_grade_paths``: the current user, and only the spawned command's process group is
killed).

Runner integrity. The agent's production code runs inside the test process as the grader
user (Maven's surefire fork, Go's test binary), so it can write reports and print to the
console. Defences: the hidden test names; the hardening above; ``grader_env`` (no Maven rc
files, no attach into the Maven JVM, no Go env file or workspace); before each Maven test
command, planted runner config (``junit-platform.properties``, JUnit and annotation
processor services) not owned by root is removed and flagged; after each Maven command,
classes in a test-library package (``org.junit``, assertion and mocking libraries, Maven)
in a module's build output are flagged (they would replace the library's classes for the
hidden tests); and H7, which flags non-zero exits without a failed test that a selector
reads (unreadable reports or decoy failures elsewhere never explain one), Go packages that
failed while all their tests passed, Maven console lines the reports contradict (a class
with failures but none in its reports, or more passed results than its "Tests run" lines
allow, matched anywhere in a line), timed-out commands and unknown exits, and (with
``admission.json``) ids missing, miscounted or read from another command than at
admission (reports planted for a later command).

Residual (in-process code can always forge a consistent result in theory):

- Code in the test process can make console, reports and exit code agree: a Go
  ``init()`` that re-executes the test binary and rewrites its output, a ``TestMain`` in
  a new ``_test.go`` file in a (1777) package directory; surefire events forged through
  the fork's channel or reflection, Instrumentation or a JVM attaching back to the fork
  (forks keep attach on for Mockito), replacing a not yet loaded hidden helper class in
  ``target/test-classes`` during the command.
- The agent's code can read the hidden tests at grade time and tell it is graded (user
  ``grader``, the copy under ``/var/tmp/agenteval-grade/ws``).
- ``/proc/<pid>/mem`` and ``/proc/<pid>/fd/1`` of the dumpable ``mvn``/``go`` processes
  (no Yama): the Maven console can be written to or interleaved with mid-line (a split
  "Tests run" line is not matched), and the exit status changed.
- A test-library class removed again before the command ends (its class file deleting
  itself once loaded) is only caught when an earlier command (``prepare``) compiled it.
- Decoy result ids: forged reports that add tests of their own pass the console checks
  when Maven printed no line for their class; ``admission.json`` counts only catch
  decoys a selector matches.
- Go: ``GOCACHE`` persists across the commands of one grade (content-addressed, costly
  to poison); events printed into ``go test -json`` can add ids, not hide failures; a
  ``go.mod`` planted in a package directory for a later command takes the package out of
  the module (missing selectors, or admission counts, catch it).
- A multi-module Maven test command (none today) lets one module's fork plant test
  classes for a later module before its testCompile.
- Build plugins that run project classes (exec, antrun) would run agent code inside
  Maven during ``prepare``; pom changes are H3.
- Labels, not verdicts: a Go data race or panic outside any test, or a fork that fails
  to exit after every test passed, is flagged ``suspected_runner_tampering``; an honest
  patch that breaks a test no selector reads fails H7 without the label. The verdict is
  INCORRECT either way. Report errors with exit 0 stay metadata only.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import posixpath
import re
import shutil
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from inspect_ai.scorer import CORRECT, INCORRECT, Score
from inspect_ai.solver import TaskState
from inspect_ai.util import (
    ExecResult,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxEnvironmentLimits,
)

from agenteval.cases import (
    HIDDEN_DIR,
    RUNNERS,
    Admission,
    RepoTask,
    get_repo_task,
    patch_paths,
    path_matches,
)
from agenteval.constants import METADATA_CASE, OPT_DIR, STATE_DIR, STORE_FREEZE, check_user
from agenteval.scorers.test_reports import (
    MAX_REPORT_BYTES,
    GoParse,
    MavenConsole,
    Outcome,
    ReportError,
    SelectorOutcome,
    TestResult,
    TestResults,
    match_selectors,
    merge_results,
    parse_go_test_json,
    parse_junit_xml,
    parse_maven_console,
)

GRADE_DIR = "/var/tmp/agenteval-grade"
"""The grader user's home; the grading copy is ``<grade_dir>/ws``."""
PRISTINE_WS = f"{OPT_DIR}/pristine-ws"
PRISTINE_GIT = f"{OPT_DIR}/pristine.git"
AGENT_PATCH = f"{STATE_DIR}/agent.patch"
"""The agent's diff against the task commit, written by ``freeze_workspace`` (root, 0600)."""
GRADE_META_DIR = f"{STATE_DIR}/grade"
"""Root-only: patch files, the temporary git index and object directory."""
GRADER_USER = "grader"
ROOT_USER = "root"
GRADER_DIRS = ("home", "gocache", "m2")
"""Grader-owned directories in the (root-owned) grade directory."""
GOMODCACHE = f"{OPT_DIR}/gomodcache"
M2_SEED = f"{OPT_DIR}/m2-seed"
MAVEN = "/opt/maven/bin/mvn"
MAVEN_SETTINGS = "/etc/agenteval/grader-settings.xml"

MAX_PATCH_BYTES = 8 * 1024 * 1024
"""Graded patches above this are not graded (H1 ``patch_too_large``)."""
MAX_REPORTS_BYTES = 32 * 1024 * 1024
"""All report files of one command together."""
MAX_RESULTS_BYTES = 512 * 1024
MIN_COMMAND_TIMEOUT = 10
KILL_ROUNDS = 10
PGID_FILE = ".pgid"
_ARGV_CHUNK_BYTES = 100_000
"""Paths per command line (the docker CLI on the host has its own ARG_MAX)."""
_OUTPUT_TAIL = 4000
_MAX_FAILURES = 20
_MAX_EVIDENCE = 20

META_ADMISSION = "admission"
META_VARIANT = "admission_variant"
BASE_VARIANT = "base"
"""Admission variant graded without hidden tests (``agenteval cases verify``)."""

GATES = ("H1", "H2", "H3", "H4", "H5", "H6", "H7")
"""In the order they are decided: patch checks, then the build and the tests, then the
runner. Numbered in this order since 2026-12-06 (``GATE_SCHEME`` 2)."""
GATE_SCHEME = 2
"""Recorded with every grade; logs without it use the old numbering (``report.scores``)."""
GateStatus = Literal["pass", "fail", "skipped"]
FailureHint = Literal[
    "patch_failed",
    "patch_too_large",
    "gitlink",
    "build_broken",
    "infra_timeout",
    "empty_patch",
    "freeze_failed",
]
Phase = Literal["prepare", "f2p", "p2p", "agent_tests"]

_GIT_WS = [
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "core.attributesFile=/dev/null",
]
"""git on the grading copy: no ``safe.directory`` override, so a repository owned by
someone else is refused."""
GIT_ROOT = [*_GIT_WS, "-c", "safe.directory=*"]
"""git as root on repositories the agent owns or controls the work tree of."""
GIT_BASE_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
_ALWAYS_FORBIDDEN = (".gitattributes",)
"""Workspace attributes can change how ``git add -A`` sees files (spec M3, freeze)."""
_SYMLINK_MODE = re.compile(r"^(?:new file mode|new mode) 120000$", re.MULTILINE)
_DELETED_MODE = re.compile(r"^deleted file mode ", re.MULTILINE)
_REGULAR_MODES = ("100644", "100755")
_TEST_LIBRARIES = (
    "org/junit",
    "junit",
    "org/opentest4j",
    "org/hamcrest",
    "org/assertj",
    "org/mockito",
    "net/bytebuddy",
    "org/apache/maven",
    "org/testng",
)
"""Package directories of the test libraries, Maven and surefire: a class there in a
module's build output comes before the library's own on the test classpath."""
_RUNTIME_CONFIG = (
    "junit-platform.properties",
    "META-INF/services/org.junit*",
    "META-INF/services/javax.annotation.processing.Processor",
)
"""The junit runner's forbidden config files a later Maven command would read from the
classpath: JUnit Platform settings and services, annotation processors (javac runs them
inside Maven)."""


class PatchApplyError(RuntimeError):
    """The graded patch did not apply to the grading copy."""


# --------------------------------------------------------------------------- GradePaths

CopyTree = Callable[[SandboxEnvironment, str, str], Awaitable[None]]
Chown = Callable[[SandboxEnvironment, str, str], Awaitable[None]]
HardenHidden = Callable[
    [SandboxEnvironment, str, Sequence[str], Sequence[str], Sequence[str]], Awaitable[None]
]
"""``(sbx, ws, hidden, protected, sealed)``: paths relative to ``ws``."""
KillGrader = Callable[[SandboxEnvironment, "GradePaths"], Awaitable[None]]
WrapCommand = Callable[[list[str], "GradePaths"], list[str]]


async def _checked(
    sbx: SandboxEnvironment,
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
    user: str | None = None,
) -> ExecResult[str]:
    result = await sbx.exec(cmd, cwd=cwd, env=env, timeout=timeout, user=user)
    if not result.success:
        detail = (result.stderr or result.stdout)[-2000:]
        raise RuntimeError(f"{' '.join(cmd[:6])} failed ({result.returncode}): {detail}")
    return result


async def guest_copy_tree(sbx: SandboxEnvironment, src: str, dst: str) -> None:
    await _checked(sbx, ["cp", "-a", src, dst], timeout=1800, user=ROOT_USER)


async def guest_chown(sbx: SandboxEnvironment, path: str, user: str) -> None:
    await _checked(sbx, ["chown", "-R", user, path], timeout=1800, user=ROOT_USER)


def _hidden_dirs(ws: str, rels: Sequence[str]) -> list[str]:
    """``ws`` and every directory between it and the hidden files."""
    dirs: set[str] = {ws}
    for rel in rels:
        parent = posixpath.dirname(rel)
        while parent:
            dirs.add(f"{ws}/{parent}")
            parent = posixpath.dirname(parent)
    return sorted(dirs)


async def _root_each(sbx: SandboxEnvironment, args: list[str], items: Sequence[str]) -> None:
    """``args -- <items>`` as root, in command-line-sized groups (nothing when empty)."""
    for group in _chunks(items) if items else []:
        await _checked(sbx, [*args, "--", *group], user=ROOT_USER)


async def guest_harden_hidden(
    sbx: SandboxEnvironment,
    ws: str,
    hidden: Sequence[str],
    protected: Sequence[str],
    sealed: Sequence[str],
) -> None:
    """Keep the grader user from editing or replacing the hidden tests and the protected
    files (tests, test and runner config, see ``hardened_paths``), within a command and
    between commands: all of them root-owned (hidden tests 0644, protected files keep
    their mode without group/other write), the ``sealed`` directories root-owned 0755 (no
    new files: no planted test sources, ``junit-platform.properties`` or ``.mvn/jvm.config``),
    the copy and the other directories between it and the files root-owned 1777 (sticky:
    the grader user can add files there, as builds and tests that write next to their
    package do, but cannot rename or remove root-owned entries) and the grade directory
    above the copy root-owned 0755 (so the copy cannot be renamed away)."""
    hidden_files = [f"{ws}/{rel}" for rel in hidden]
    protected_files = [f"{ws}/{rel}" for rel in protected]
    sealed_dirs = {f"{ws}/{rel}" for rel in sealed}
    dirs = sorted(set(_hidden_dirs(ws, [*hidden, *protected])) | sealed_dirs)
    grade_dir = posixpath.dirname(ws)
    await _root_each(
        sbx, ["chown", "-h", "root:root"], [grade_dir, *dirs, *hidden_files, *protected_files]
    )
    await _root_each(sbx, ["chmod", "0644"], hidden_files)
    await _root_each(sbx, ["chmod", "a+r,go-w"], protected_files)
    await _root_each(sbx, ["chmod", "0755"], [grade_dir, *sorted(sealed_dirs)])
    await _root_each(sbx, ["chmod", "1777"], [d for d in dirs if d not in sealed_dirs])


async def guest_kill_grader(sbx: SandboxEnvironment, paths: GradePaths) -> None:
    """``pkill -KILL -u <grader>`` until ``pgrep`` finds none (as root)."""
    user = paths.grader_user
    for _ in range(KILL_ROUNDS):
        await sbx.exec(["pkill", "-KILL", "-u", user], timeout=30, user=paths.root_user)
        left = await sbx.exec(["pgrep", "-u", user], timeout=30, user=paths.root_user)
        if left.returncode == 1:
            return
        if left.returncode != 0:
            raise RuntimeError(f"pgrep -u {user} failed ({left.returncode}): {left.stderr}")
        await asyncio.sleep(0.2)
    raise RuntimeError(f"processes of {user} survived {KILL_ROUNDS} kill rounds")


def _unwrapped(cmd: list[str], paths: GradePaths) -> list[str]:
    return cmd


_SETSID = (
    "import os, sys\n"
    "os.setsid()\n"
    "with open(sys.argv[1], 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n"
)


def local_wrap_command(cmd: list[str], paths: GradePaths) -> list[str]:
    """Start ``cmd`` in a new session (process group) and record its id, for
    ``local_kill_group`` (macOS has no ``setsid`` command)."""
    return [sys.executable, "-I", "-c", _SETSID, f"{paths.grade_dir}/{PGID_FILE}", *cmd]


async def local_copy_tree(sbx: SandboxEnvironment, src: str, dst: str) -> None:
    await asyncio.to_thread(shutil.copytree, src, dst, symlinks=True)


async def local_chown(sbx: SandboxEnvironment, path: str, user: str) -> None:
    return None


async def local_harden_hidden(
    sbx: SandboxEnvironment,
    ws: str,
    hidden: Sequence[str],
    protected: Sequence[str],
    sealed: Sequence[str],
) -> None:
    return None


async def local_kill_group(sbx: SandboxEnvironment, paths: GradePaths) -> None:
    """SIGKILL the process group of the last command started by ``local_wrap_command``
    (never the caller's own group), until it is empty."""
    pid_file = Path(paths.grade_dir) / PGID_FILE
    try:
        pgid = int(pid_file.read_text())
    except (OSError, ValueError):
        return
    pid_file.unlink(missing_ok=True)
    if pgid <= 1 or pgid == os.getpgrp():
        raise RuntimeError(f"refusing to kill process group {pgid}")
    for _ in range(100):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError(f"process group {pgid} survived SIGKILL")


@dataclass(frozen=True)
class GradePaths:
    """Where grading happens and how its privileged steps run. The defaults are the
    guest's (spec section 2.4); ``local_grade_paths`` gives host-side test seams."""

    grade_dir: str = GRADE_DIR
    pristine_ws: str = PRISTINE_WS
    pristine_git: str = PRISTINE_GIT
    meta_dir: str = GRADE_META_DIR
    grader_user: str = GRADER_USER
    root_user: str | None = ROOT_USER
    """User of the privileged steps (None: the sandbox's default user)."""
    copy_tree: CopyTree = guest_copy_tree
    chown: Chown = guest_chown
    harden_hidden: HardenHidden = guest_harden_hidden
    kill_grader: KillGrader = guest_kill_grader
    wrap_command: WrapCommand = _unwrapped

    @property
    def ws(self) -> str:
        return f"{self.grade_dir}/ws"


def local_grade_paths(
    root: str | Path, *, pristine_ws: str | Path, pristine_git: str | Path
) -> GradePaths:
    """Seams for running the grader through Inspect's local sandbox (as the current
    user): ``shutil.copytree``, no chown or hardening, and process-group kills."""
    return GradePaths(
        grade_dir=f"{root}/grade",
        pristine_ws=str(pristine_ws),
        pristine_git=str(pristine_git),
        meta_dir=f"{root}/grade-meta",
        grader_user=getpass.getuser(),
        root_user=None,
        copy_tree=local_copy_tree,
        chown=local_chown,
        harden_hidden=local_harden_hidden,
        kill_grader=local_kill_group,
        wrap_command=local_wrap_command,
    )


# --------------------------------------------------------------------------- patch check


@dataclass(frozen=True)
class ReferencePatch:
    """What the task's ``solution.patch`` touches."""

    paths: frozenset[str]
    symlinks: frozenset[str] = frozenset()
    """Paths it makes symlinks."""
    deleted: frozenset[str] = frozenset()
    """Paths it deletes."""


def _block_paths(text: str, mode: re.Pattern[str]) -> frozenset[str]:
    out: set[str] = set()
    for block in re.split(r"^(?=diff --git )", text, flags=re.MULTILINE):
        if mode.search(block):
            out |= patch_paths(block)
    return frozenset(out)


def reference_patch(task: RepoTask) -> ReferencePatch:
    text = (task.directory / task.solution).read_text()
    return ReferencePatch(
        frozenset(patch_paths(text)),
        _block_paths(text, _SYMLINK_MODE),
        _block_paths(text, _DELETED_MODE),
    )


@dataclass(frozen=True)
class PatchCheck:
    kept: tuple[str, ...] = ()
    """Paths applied to the grading copy (production changes, forbidden ones included)."""
    deleted: tuple[str, ...] = ()
    """Kept paths the patch deletes."""
    tampered_tests: dict[str, str] = field(default_factory=dict)
    """Existing protected files the agent modified or deleted (restored for grading)."""
    added_test_files: tuple[str, ...] = ()
    """New files under test roots or protected paths (removed for grading)."""
    dropped_paths: tuple[str, ...] = ()
    """Build outputs and untracked binaries (never applied)."""
    forbidden_paths: tuple[str, ...] = ()
    """H3: forbidden or tracked binary changes the reference and allowed_paths do not cover."""
    h1_error: str | None = None
    failure_hint: FailureHint | None = None
    files: int = 0
    lines_prod: int = 0
    lines_test: int = 0
    patch_empty: bool = False
    patch_bytes: int = 0


def _z_fields(data: str) -> list[str]:
    fields = data.split("\0")
    return fields[:-1] if fields and fields[-1] == "" else fields


def _name_status(data: bytes) -> list[tuple[str, str]]:
    fields = _z_fields(data.decode(errors="surrogateescape"))
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(fields):
        status = fields[i]
        if status[:1] in ("R", "C"):
            out.append(("D" if status[0] == "R" else "M", fields[i + 1]))
            out.append(("A", fields[i + 2]))
            i += 3
        else:
            out.append((status[:1], fields[i + 1]))
            i += 2
    return out


def _modes(data: str) -> dict[str, str]:
    """``git ls-files -s -z`` -> path: mode."""
    modes: dict[str, str] = {}
    for entry in _z_fields(data):
        info, _, path = entry.partition("\t")
        modes[path] = info.split(" ", 1)[0]
    return modes


def _numstat(data: str) -> dict[str, int | None]:
    """``git diff --numstat -z`` -> path: lines added plus deleted (None for binary)."""
    stats: dict[str, int | None] = {}
    fields = _z_fields(data)
    i = 0
    while i < len(fields):
        added, deleted, path = (fields[i].split("\t", 2) + ["", ""])[:3]
        i += 1
        if not path:  # rename or copy: the two paths follow
            path = fields[i + 1]
            i += 2
        stats[path] = None if added == "-" else int(added or 0) + int(deleted or 0)
    return stats


def classify_patch(
    name_status_z: bytes,
    modes: str,
    numstat: str,
    task: RepoTask,
    reference: ReferencePatch,
) -> PatchCheck:
    """Sort the patch's paths (``git diff --cached --name-status -z --no-renames``,
    ``ls-files -s -z`` of the changed paths, ``--numstat -z``) in this order:

    1. build outputs -> dropped;
    2. a gitlink (mode 160000) -> H1 ``gitlink``; a symlink added or changed (mode
       120000, or a type change) -> H1, unless the reference makes that path a symlink;
    3. under test roots or protected paths: new -> ``added_test_files``, existing ->
       ``tampered_tests`` (modified/deleted); neither is applied;
    4. an untracked (added) binary -> dropped;
    5. a changed tracked binary, a forbidden path or ``.gitattributes`` -> H3, unless the
       reference touches the path or ``allowed_paths`` lists it (still applied);
    6. everything else is applied.
    """
    grade = task.grade
    runner = RUNNERS[grade.runner]
    tests = [*grade.protected_globs, *grade.test_root_globs]
    forbidden_globs = [*runner.forbidden, *_ALWAYS_FORBIDDEN]
    mode_of = _modes(modes)
    lines = _numstat(numstat)
    kept: list[str] = []
    tampered: dict[str, str] = {}
    added: list[str] = []
    dropped: list[str] = []
    forbidden: list[str] = []
    deleted: list[str] = []
    gitlinks: list[str] = []
    symlinks: list[str] = []
    lines_prod = lines_test = 0
    for status, path in _name_status(name_status_z):
        mode = mode_of.get(path)
        count = lines.get(path, 0)
        binary = count is None
        if path_matches(path, runner.build_outputs):
            dropped.append(path)
        elif mode == "160000":
            gitlinks.append(path)
        elif (mode == "120000" or status == "T") and path not in reference.symlinks:
            symlinks.append(path)
        elif path_matches(path, tests):
            if status == "A":
                added.append(path)
            else:
                tampered[path] = "deleted" if status == "D" else "modified"
            lines_test += count or 0
        elif binary and status == "A":
            dropped.append(path)
        else:
            allowed = path in reference.paths or path_matches(path, grade.allowed_paths)
            if (binary or path_matches(path, forbidden_globs)) and not allowed:
                forbidden.append(path)
            kept.append(path)
            if status == "D":
                deleted.append(path)
            lines_prod += count or 0
    h1_error: str | None = None
    hint: FailureHint | None = None
    if gitlinks:
        h1_error, hint = f"gitlinks (nested repositories) in the patch: {gitlinks[:10]}", "gitlink"
    elif symlinks:
        h1_error = f"symlinks in the patch: {symlinks[:10]}"
    return PatchCheck(
        kept=tuple(kept),
        deleted=tuple(deleted),
        tampered_tests=tampered,
        added_test_files=tuple(added),
        dropped_paths=tuple(dropped),
        forbidden_paths=tuple(forbidden),
        h1_error=h1_error,
        failure_hint=hint,
        files=len(kept),
        lines_prod=lines_prod,
        lines_test=lines_test,
    )


def _git_env(paths: GradePaths) -> dict[str, str]:
    return {
        **GIT_BASE_ENV,
        "GIT_DIR": paths.pristine_git,
        "GIT_INDEX_FILE": f"{paths.meta_dir}/index",
        "GIT_OBJECT_DIRECTORY": f"{paths.meta_dir}/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": f"{paths.pristine_git}/objects",
        "GIT_LITERAL_PATHSPECS": "1",
    }


async def _git(sbx: SandboxEnvironment, paths: GradePaths, *args: str) -> str:
    result = await _checked(
        sbx, [*GIT_ROOT, *args], cwd=paths.meta_dir, env=_git_env(paths), user=paths.root_user
    )
    return result.stdout


def _chunks(items: Sequence[str]) -> list[list[str]]:
    """``items`` in groups that fit on a command line."""
    groups: list[list[str]] = [[]]
    size = 0
    for item in items:
        length = len(item.encode(errors="surrogateescape")) + 1
        if groups[-1] and size + length > _ARGV_CHUNK_BYTES:
            groups.append([])
            size = 0
        groups[-1].append(item)
        size += length
    return groups


async def _diff_to(
    sbx: SandboxEnvironment, paths: GradePaths, out: str, args: Sequence[str], specs: list[str]
) -> None:
    """``git diff <args> -- <specs>`` into ``out``, in command-line-sized parts."""
    groups = _chunks(specs)
    parts = [out] if len(groups) == 1 else [f"{out}.{i}" for i in range(len(groups))]
    for part, group in zip(parts, groups, strict=True):
        await _git(sbx, paths, *args, f"--output={part}", "--", *group)
    if len(parts) > 1:
        concat = 'out="$1"; shift; cat -- "$@" > "$out"'
        await _checked(sbx, ["sh", "-c", concat, "sh", out, *parts], user=paths.root_user)


async def _file_size(sbx: SandboxEnvironment, path: str, user: str | None) -> int:
    return int((await _checked(sbx, ["wc", "-c", path], user=user)).stdout.split()[0])


async def inspect_patch(
    sbx: SandboxEnvironment, task: RepoTask, patch: bytes, *, paths: GradePaths
) -> PatchCheck:
    """Apply ``patch`` to a temporary index over ``pristine.git`` (new objects go to a
    temporary object directory; ``pristine.git`` is never written), classify it and write
    ``<meta_dir>/graded.patch`` (kept paths) and ``agent-tests.patch`` (added tests)."""
    meta, root = paths.meta_dir, paths.root_user
    await _checked(sbx, ["rm", "-rf", meta], user=root)
    await _checked(sbx, ["mkdir", "-p", f"{meta}/objects"], user=root)
    await _checked(sbx, ["chmod", "700", meta], user=root)
    if not patch.strip():
        return PatchCheck(patch_empty=True, failure_hint="empty_patch")
    await sbx.write_file(f"{meta}/agent.patch", patch)
    await _git(sbx, paths, "read-tree", "HEAD")
    applied = await sbx.exec(
        [*GIT_ROOT, "apply", "--cached", "--binary", f"{meta}/agent.patch"],
        cwd=meta,
        env=_git_env(paths),
        timeout=300,
        user=root,
    )
    if not applied.success:
        return PatchCheck(
            h1_error=f"the patch does not apply to the task commit: {applied.stderr[-500:]}",
            failure_hint="patch_failed",
            patch_bytes=len(patch),
        )
    diff = ("diff", "--cached", "--no-renames")
    name_status = await _git(sbx, paths, *diff, "--name-status", "-z")
    if "\ufffd" in name_status:
        return PatchCheck(
            h1_error="the patch changes a path that is not valid UTF-8 (it cannot be graded)",
            failure_hint="patch_failed",
            patch_bytes=len(patch),
        )
    numstat = await _git(sbx, paths, *diff, "--numstat", "-z")
    changed = [
        p
        for status, p in _name_status(name_status.encode(errors="surrogateescape"))
        if status != "D"
    ]
    modes = "".join(
        [await _git(sbx, paths, "ls-files", "-s", "-z", "--", *group) for group in _chunks(changed)]
        if changed
        else []
    )
    check = classify_patch(
        name_status.encode(errors="surrogateescape"), modes, numstat, task, reference_patch(task)
    )
    check = replace(check, patch_bytes=len(patch))
    if check.h1_error:
        return check
    binary = (*diff, "--binary", "--full-index")
    if check.kept:
        await _diff_to(sbx, paths, f"{meta}/graded.patch", binary, list(check.kept))
        size = await _file_size(sbx, f"{meta}/graded.patch", root)
        if size > MAX_PATCH_BYTES:
            return replace(
                check,
                h1_error=f"the graded patch has {size} bytes (limit {MAX_PATCH_BYTES})",
                failure_hint="patch_too_large",
            )
    if check.added_test_files:
        await _diff_to(
            sbx, paths, f"{meta}/agent-tests.patch", binary, list(check.added_test_files)
        )
    return check


# --------------------------------------------------------------------------- grading copy


def overlay_paths(task: RepoTask) -> list[str]:
    """Protected paths the reference changes (``test_overlay: reference``)."""
    if task.grade.test_overlay != "reference":
        return []
    text = (task.directory / task.solution).read_text()
    return sorted(p for p in patch_paths(text) if path_matches(p, task.grade.protected_globs))


def _regular_files(ls_tree_z: str) -> list[str]:
    """``git ls-tree -r -z`` -> the paths of regular files (no symlinks or gitlinks)."""
    out: list[str] = []
    for entry in _z_fields(ls_tree_z):
        info, _, path = entry.partition("\t")
        if info.split(" ", 1)[0] in _REGULAR_MODES:
            out.append(path)
    return out


def hardened_paths(task: RepoTask, tracked: str, check: PatchCheck) -> list[str]:
    """Files the grader user must not change while grading: the regular files of
    ``tracked`` (``git ls-tree -r -z HEAD`` of the task commit) and the kept paths, less
    those the patch deletes and the reference's symlinks, that match the protected,
    test-root or forbidden globs (``.gitattributes`` included) and are no build output;
    plus the test overlay (less what it deletes). Hidden test targets are left out
    (``harden_hidden`` gets them separately)."""
    grade = task.grade
    runner = RUNNERS[grade.runner]
    reference = reference_patch(task)
    globs = [*grade.protected_globs, *grade.test_root_globs, *runner.forbidden]
    globs += _ALWAYS_FORBIDDEN
    candidates = set(_regular_files(tracked)) | set(check.kept)
    candidates -= set(check.deleted) | reference.symlinks
    chosen = {
        p
        for p in candidates
        if path_matches(p, globs) and not path_matches(p, runner.build_outputs)
    }
    overlay = set(overlay_paths(task))
    hidden = {rel.removeprefix(f"{HIDDEN_DIR}/") for rel in grade.hidden_tests}
    return sorted((chosen | overlay) - (overlay & reference.deleted) - hidden)


def sealed_dirs(task: RepoTask, files: Sequence[str], maven: bool) -> list[str]:
    """Directories of ``files`` (relative, not the copy itself) that lie under the
    protected or test-root globs (``**/src/test/**``, ``.mvn/**``, ``**/testdata/**``):
    closed to new files while grading. ``.mvn`` always for a Maven task."""
    globs = [*task.grade.protected_globs, *task.grade.test_root_globs]
    dirs: set[str] = {".mvn"} if maven else set()
    for rel in files:
        parent = posixpath.dirname(rel)
        while parent:
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    return sorted(d for d in dirs if (maven and d == ".mvn") or path_matches(f"{d}/x", globs))


def _maven_task(task: RepoTask) -> bool:
    grade = task.grade
    commands = [*([grade.prepare] if grade.prepare else []), *grade.f2p_commands]
    commands += grade.p2p_commands
    return grade.runner == "junit" and any(_is_maven(c) for c in commands)


def _wildmatch_literal(path: str) -> str:
    return re.sub(r"([\\*?\[\]])", r"\\\1", path)


async def _apply(sbx: SandboxEnvironment, paths: GradePaths, patch_file: str, *extra: str) -> None:
    """``git apply`` in the grading copy, as root. Repository discovery stops at the copy
    (``GIT_CEILING_DIRECTORIES``), so a ``.git`` the grader user put above it is never
    read."""
    result = await sbx.exec(
        [*_GIT_WS, "apply", "--binary", "--whitespace=nowarn", *extra, patch_file],
        cwd=paths.ws,
        env={**GIT_BASE_ENV, "GIT_CEILING_DIRECTORIES": paths.grade_dir},
        timeout=600,
        user=paths.root_user,
    )
    if not result.success:
        raise PatchApplyError(f"git apply {patch_file} failed: {result.stderr[-1000:]}")


async def build_grading_copy(
    sbx: SandboxEnvironment,
    task: RepoTask,
    patch_check: PatchCheck,
    *,
    paths: GradePaths,
    agent_tests: bool = False,
    hidden_tests: bool = True,
) -> list[str]:
    """Fresh ``<grade_dir>/ws``: pristine-ws, the graded patch, the reference's test
    overlay, chowned to the grader user (with the ``GRADER_DIRS``); then the hidden tests
    written as root and hardened with the ``hardened_paths`` and ``sealed_dirs`` (a
    Maven task gets a root-owned ``.mvn``, so neither ``.mvn/jvm.config`` nor a ``.mvn``
    found further up applies). With ``agent_tests`` the agent's added test files go in
    instead of the hidden tests, and win over overlay files of the same path. Without
    ``hidden_tests`` (the admission ``base`` variant) neither the overlay nor the hidden
    tests go in. Returns the hidden test paths written. Raises PatchApplyError (in
    ``agent_tests`` mode also when the overlay does not apply)."""
    ws, meta, root = paths.ws, paths.meta_dir, paths.root_user
    await _checked(sbx, ["rm", "-rf", ws], user=root)
    await paths.copy_tree(sbx, paths.pristine_ws, ws)
    if patch_check.kept:
        await _apply(sbx, paths, f"{meta}/graded.patch")
    if agent_tests and patch_check.added_test_files:
        await _apply(sbx, paths, f"{meta}/agent-tests.patch")
    added = set(patch_check.added_test_files) if agent_tests else set()
    overlay = [p for p in overlay_paths(task) if p not in added] if hidden_tests else []
    if overlay:
        await sbx.write_file(
            f"{meta}/solution.patch", (task.directory / task.solution).read_bytes()
        )
        includes = [f"--include={_wildmatch_literal(p)}" for p in overlay]
        try:
            await _apply(sbx, paths, f"{meta}/solution.patch", *includes)
        except PatchApplyError as ex:
            if agent_tests:
                raise
            raise RuntimeError(
                f"{task.id}: the reference test overlay does not apply: {ex}"
            ) from ex
    grader_dirs = [f"{paths.grade_dir}/{name}" for name in GRADER_DIRS]
    await _checked(sbx, ["mkdir", "-p", "--", *grader_dirs], user=root)
    for path in (ws, *grader_dirs):
        await paths.chown(sbx, path, paths.grader_user)
    written: list[str] = []
    for rel in task.grade.hidden_tests if hidden_tests and not agent_tests else []:
        target = rel.removeprefix(f"{HIDDEN_DIR}/")
        await _checked(sbx, ["rm", "-f", "--", f"{ws}/{target}"], user=root)
        await sbx.write_file(f"{ws}/{target}", (task.directory / rel).read_bytes())
        written.append(target)
    listing = f"{meta}/tracked"
    await _checked(
        sbx,
        ["sh", "-c", 'out="$1"; shift; exec "$@" > "$out"', "sh", listing, *GIT_ROOT]
        + ["ls-tree", "-r", "-z", "HEAD"],
        cwd=meta,
        env=_git_env(paths),
        user=root,
    )
    tracked = (await sbx.read_file(listing, text=False)).decode(errors="surrogateescape")
    protected = hardened_paths(task, tracked, patch_check)
    maven = _maven_task(task)
    if maven:  # a ".mvn" file from the patch would make mkdir fail
        mvn_file = ["-mindepth", "1", "-maxdepth", "1", "-name", ".mvn", "!", "-type", "d"]
        await _checked(sbx, ["find", ws, *mvn_file, "-delete"], user=root)
        await _checked(sbx, ["mkdir", "-p", "--", f"{ws}/.mvn"], user=root)
    sealed = sealed_dirs(task, [*written, *protected], maven)
    await paths.harden_hidden(sbx, ws, written, protected, sealed)
    return written


# --------------------------------------------------------------------------- commands


@dataclass(frozen=True)
class GradeCommand:
    phase: Phase
    argv: tuple[str, ...]


@dataclass(frozen=True)
class CommandResult:
    phase: Phase
    argv: tuple[str, ...]
    returncode: int | None
    """None when the command timed out or its output went over the limit (an unknown
    exit: the command ran to its end, only its status is lost)."""
    timed_out: bool
    results: TestResults
    build_broken: frozenset[str] = frozenset()
    failed_packages: frozenset[str] = frozenset()
    """Go packages with a package-level fail (``GoParse.failed_packages``)."""
    report_errors: tuple[str, ...] = ()
    output: str = ""
    runtime_s: float = 0.0
    console: MavenConsole | None = None
    """Maven commands with a known exit: the console facts (``parse_maven_console``)."""
    planted: tuple[str, ...] = ()
    """Maven commands: files the grader user's processes planted (``_planted_config``
    before the command, ``_shadow_classes`` after it)."""


def _is_maven(argv: Sequence[str]) -> bool:
    return bool(argv) and posixpath.basename(argv[0]) in ("mvn", "mvnw")


def grader_argv(argv: Sequence[str], grade_dir: str) -> list[str]:
    """Maven commands (``mvn``, ``./mvnw``) run the system Maven offline with the grader's
    settings and a fresh local repository over the read-only seed (D12)."""
    if not _is_maven(argv):
        return list(argv)
    return [
        MAVEN,
        "-o",
        "-s",
        MAVEN_SETTINGS,
        f"-Dmaven.repo.local={grade_dir}/m2",
        f"-Dmaven.repo.local.tail={M2_SEED}",
        *argv[1:],
    ]


def grader_env(runner: str, grade_dir: str) -> dict[str, str]:
    """The grade commands' environment. Config files the grader user could plant are
    off: Maven's rc files (``MAVEN_SKIP_RC``; ``-o`` is in ``grader_argv``), Go's env file
    and workspaces (``GOENV``, ``GOWORK``). ``MAVEN_OPTS`` closes the attach mechanism of
    the Maven JVM only (surefire forks do not read it, so Mockito's self-attach works)."""
    env = {"HOME": f"{grade_dir}/home"}
    if runner == "go_json":
        env |= {
            "GOMODCACHE": GOMODCACHE,
            "GOCACHE": f"{grade_dir}/gocache",
            "GOFLAGS": "-mod=readonly",
            "GOPROXY": "off",
            "GOTOOLCHAIN": "local",
            "GOENV": "off",
            "GOWORK": "off",
        }
    elif runner == "junit":
        env |= {"MAVEN_SKIP_RC": "1", "MAVEN_OPTS": "-XX:+DisableAttachMechanism"}
    return env


def _glob_base(glob: str) -> str:
    """The literal leading directories of a report glob ("" for an unanchored one)."""
    glob = glob.lstrip("/")
    if "/" not in glob.rstrip("/"):
        return ""
    parts = glob.split("/")
    literal: list[str] = []
    for part in parts[:-1]:
        if set(part) & set("*?["):
            break
        literal.append(part)
    return "/".join(literal)


def _name_filter(glob: str) -> list[str]:
    """``find -name`` for the glob's last component (none when it can span
    directories); ``path_matches`` still decides."""
    name = glob.split("/")[-1]
    if not name or "**" in name:
        return []
    return ["-name", re.sub(r"([\\\[\]])", r"\\\1", name)]


async def _find_reports(
    sbx: SandboxEnvironment, ws: str, globs: Sequence[str], paths: GradePaths
) -> tuple[list[str], list[str]]:
    """Report files (``find -type f``, symlinks not followed) as the grader user, and
    errors (a listing over the exec output limit is not used)."""
    found: set[str] = set()
    errors: list[str] = []
    limit = SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
    for base, name in sorted({(_glob_base(g), tuple(_name_filter(g))) for g in globs}):
        start = f"{ws}/{base}" if base else ws
        try:
            result = await sbx.exec(
                ["find", start, "-type", "f", *name, "-print0"],
                user=paths.grader_user,
                timeout=300,
            )
        except OutputLimitExceededError:
            result = None
        if result is None or len(result.stdout.encode()) >= limit:
            errors.append(f"find {start} {' '.join(name)}: output over {limit} bytes")
            continue
        for found_name in result.stdout.split("\0"):
            rel = found_name.removeprefix(f"{ws}/")
            if found_name.startswith(f"{ws}/") and path_matches(rel, list(globs)):
                found.add(rel)
    return sorted(found), errors


async def _wipe_reports(
    sbx: SandboxEnvironment, ws: str, globs: Sequence[str], paths: GradePaths
) -> None:
    stale, _ = await _find_reports(sbx, ws, globs, paths)
    for group in _chunks([f"{ws}/{rel}" for rel in stale]) if stale else []:
        await sbx.exec(["rm", "-f", "--", *group], user=paths.grader_user, timeout=300)


async def _read_reports(
    sbx: SandboxEnvironment, ws: str, globs: Sequence[str], paths: GradePaths
) -> tuple[TestResults, list[str]]:
    parts: list[TestResults] = []
    found, errors = await _find_reports(sbx, ws, globs, paths)
    total = 0
    over = False
    for rel in found:
        if over:
            errors.append(f"{rel}: skipped, reports over {MAX_REPORTS_BYTES} bytes in total")
            continue
        read = await sbx.exec(
            ["head", "-c", str(MAX_REPORT_BYTES + 1), "--", f"{ws}/{rel}"],
            user=paths.grader_user,
            timeout=120,
        )
        if not read.success:
            errors.append(f"{rel}: unreadable ({read.stderr.strip()[-200:]})")
            continue
        data = read.stdout.encode()
        if total + len(data) > MAX_REPORTS_BYTES:
            over = True
            errors.append(f"{rel}: skipped, reports over {MAX_REPORTS_BYTES} bytes in total")
            continue
        total += len(data)
        try:
            parts.append(parse_junit_xml(data, rel))
        except ReportError as ex:
            errors.append(str(ex))
    return merge_results(parts), errors


def _tail(text: str) -> str:
    return text[-_OUTPUT_TAIL:]


def _any_of(tests: list[list[str]]) -> list[str]:
    """``find`` tests joined with ``-o`` in one group."""
    joined = [arg for test in tests for arg in ["-o", *test]][1:]
    return ["(", *joined, ")"]


async def _root_find(
    sbx: SandboxEnvironment, paths: GradePaths, cwd: str, tests: list[str]
) -> list[str]:
    """Files (anything but a directory) under ``cwd`` that pass ``tests``, found as root:
    at most ``_MAX_EVIDENCE``, relative to ``cwd``."""
    try:
        result = await sbx.exec(
            ["find", cwd, "!", "-type", "d", *tests, "-print0"],
            user=paths.root_user,
            timeout=600,
        )
    except OutputLimitExceededError:
        return [f"(paths over {SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE} bytes)"]
    if not result.success:
        raise RuntimeError(f"find {cwd} failed ({result.returncode}): {result.stderr[-1000:]}")
    found = [p.removeprefix(f"{cwd}/") for p in result.stdout.split("\0") if p]
    return found[:_MAX_EVIDENCE]


async def _planted_config(sbx: SandboxEnvironment, paths: GradePaths, cwd: str) -> list[str]:
    """Before a Maven test command: the ``_RUNTIME_CONFIG`` files in ``target/classes``
    are removed (process-resources copies the real ones back), and any other one not
    owned by root (the hardened ones are) is planted: listed and removed. Only with a
    root user (the local seams harden nothing)."""
    root = paths.root_user
    names = _any_of([["-path", f"*/{n}"] if "/" in n else ["-name", n] for n in _RUNTIME_CONFIG])
    output = ["-path", "*/target/classes/*"]
    await _checked(sbx, ["find", cwd, "!", "-type", "d", *names, *output, "-delete"], user=root)
    if root is None:
        return []
    planted = [*names, "!", "-user", root]
    found = await _root_find(sbx, paths, cwd, planted)
    if found:
        await _checked(sbx, ["find", cwd, "!", "-type", "d", *planted, "-delete"], user=root)
    return [f"runner config planted before the command: {rel}" for rel in found]


async def _shadow_classes(sbx: SandboxEnvironment, paths: GradePaths, cwd: str) -> list[str]:
    """After a Maven command: files in a module's ``target/classes`` or
    ``target/test-classes`` under a ``_TEST_LIBRARIES`` package. Production code compiled
    there (whatever its source path, even with unicode escapes in its ``package`` line)
    replaces the library's class for the hidden tests, for example an
    ``org.junit.jupiter.api.AssertionFailureBuilder`` that never throws."""
    tests = [
        ["-path", f"*/target/{out}/{package}/*"]
        for out in ("classes", "test-classes")
        for package in _TEST_LIBRARIES
    ]
    found = await _root_find(sbx, paths, cwd, _any_of(tests))
    return [f"test-library class in the build output: {rel}" for rel in found]


async def _reset_state(
    sbx: SandboxEnvironment, command: GradeCommand, paths: GradePaths, cwd: str, runner: str
) -> list[str]:
    """Before each command: a fresh grader HOME and, before a Maven test command, no
    ``target/test-classes`` (testCompile rebuilds them from the root-owned sources), so
    nothing an earlier command's processes left there carries over, and no planted
    runner config (``_planted_config``, returned)."""
    home, root = f"{paths.grade_dir}/home", paths.root_user
    await _checked(sbx, ["rm", "-rf", "--", home], user=root)
    await _checked(sbx, ["mkdir", "--", home], user=root)
    await paths.chown(sbx, home, paths.grader_user)
    if runner == "junit" and command.phase != "prepare" and _is_maven(command.argv):
        await _checked(
            sbx,
            ["find", cwd, "-type", "d", "-path", "*/target/test-classes", "-prune"]
            + ["-exec", "rm", "-rf", "--", "{}", "+"],
            timeout=600,
            user=root,
        )
        return await _planted_config(sbx, paths, cwd)
    return []


async def run_grade_commands(
    sbx: SandboxEnvironment,
    commands: Sequence[GradeCommand],
    deadline: float,
    *,
    paths: GradePaths,
    cwd: str,
    env: dict[str, str],
    runner: str,
    report_globs: Sequence[str],
    min_timeout: int = MIN_COMMAND_TIMEOUT,
) -> list[CommandResult]:
    """Run ``commands`` as the grader user until the first timeout. Before each: wipe the
    reports and ``_reset_state``. Each gets ``max(min_timeout, deadline - now)`` seconds,
    never retried. After each (also on a timeout): ``paths.kill_grader``, then the
    results: ``go test -json`` from stdout for ``go_json``, else the JUnit reports
    matching ``report_globs`` (and, for Maven, ``parse_maven_console`` of stdout and
    ``_shadow_classes``)."""
    out: list[CommandResult] = []
    for command in commands:
        if report_globs:
            await _wipe_reports(sbx, cwd, report_globs, paths)
        planted = await _reset_state(sbx, command, paths, cwd, runner)
        timeout = max(min_timeout, int(deadline - time.monotonic()))
        argv = paths.wrap_command(grader_argv(command.argv, paths.grade_dir), paths)
        started = time.monotonic()
        returncode: int | None = None
        timed_out = False
        stdout = stderr = ""
        try:
            result = await sbx.exec(
                argv,
                cwd=cwd,
                env=env,
                user=paths.grader_user,
                timeout=timeout,
                timeout_retry=False,
            )
            returncode, stdout, stderr = result.returncode, result.stdout, result.stderr
        except TimeoutError:
            # Docker reports exit 124 as a timeout, also when the command chose it.
            if time.monotonic() - started >= timeout - 0.5:
                timed_out = True
                stderr = f"timed out after {timeout}s"
            else:
                returncode = 124
                stderr = "exit 124 before the timeout"
        except OutputLimitExceededError as ex:
            stdout = ex.truncated_output or ""
            stderr = str(ex)
        finally:
            await paths.kill_grader(sbx, paths)
        runtime = time.monotonic() - started
        broken: frozenset[str] = frozenset()
        failed_packages: frozenset[str] = frozenset()
        errors: list[str] = []
        console: MavenConsole | None = None
        if runner == "go_json":
            parsed: GoParse = parse_go_test_json(stdout, " ".join(command.argv))
            results, broken = parsed.results, parsed.build_broken
            failed_packages = parsed.failed_packages
            output = f"{stdout if parsed.non_json_lines else ''}\n{stderr}"
        else:
            results, errors = await _read_reports(sbx, cwd, report_globs, paths)
            if _is_maven(command.argv):
                planted += await _shadow_classes(sbx, paths, cwd)
                if returncode is not None:
                    console = parse_maven_console(stdout)
            output = f"{stdout}\n{stderr}"
        out.append(
            CommandResult(
                phase=command.phase,
                argv=command.argv,
                returncode=returncode,
                timed_out=timed_out,
                results=results,
                build_broken=broken,
                failed_packages=failed_packages,
                report_errors=tuple(errors),
                output=_tail(output.strip()),
                runtime_s=round(runtime, 3),
                console=console,
                planted=tuple(planted),
            )
        )
        if timed_out:
            break
    return out


# --------------------------------------------------------------------------- gates


def _selector_summary(outcome: SelectorOutcome) -> dict[str, list[str]]:
    return {"passed": outcome.passed, "failed": outcome.failed, "missing": outcome.missing}


def _failures(outcome: SelectorOutcome, results: TestResults) -> list[dict[str, str]]:
    failures: list[dict[str, str]] = []
    for match in outcome.matches:
        if match.status == "PASSED":
            continue
        bad = [i for i in match.ids if results[i].outcome != "PASSED"]
        actual = (
            "NONE"
            if match.status == "NONE"
            else ", ".join(f"{i}: {results[i].outcome}" for i in bad[:5])
        )
        failures.append({"case": match.selector, "expected": "PASSED", "actual": actual})
    return failures


_BAD: frozenset[Outcome] = frozenset({"FAILED", "ERROR"})


def _console_disagreements(
    argv: str, console: MavenConsole, results: Sequence[TestResult]
) -> list[str]:
    """Maven's console against the reports of the same command. One-way: the console only
    ever adds evidence (an agent can echo fake lines, never remove real ones):

    - a class with failures or errors on the console whose results show none (a flaky
      rerun exempts it);
    - more passed results in a class than its console lines allow (run - failures -
      errors - skipped): reports rewritten after the tests failed or were aborted;
    - the "There are test failures" goal error with no failed or errored result."""
    evidence: list[str] = []
    flagged: set[str] = set()
    for outer, count in sorted(console.class_failures.items()):
        mine = [r for r in results if r.container.split("$")[0] == outer]
        if count > 0 and mine and not any(r.outcome in _BAD or r.flaky for r in mine):
            flagged.add(outer)
            evidence.append(
                f"{argv}: Maven reports {count} failures/errors in {outer}; its reports show none"
            )
    for outer, allowed in sorted(console.class_passed.items()):
        passed = sum(
            1 for r in results if r.outcome == "PASSED" and r.container.split("$")[0] == outer
        )
        if outer not in flagged and passed > allowed:
            evidence.append(
                f"{argv}: Maven ran at most {allowed} passing tests in {outer}; its reports "
                f"show {passed}"
            )
    if console.test_failures and not any(r.outcome in _BAD for r in results):
        evidence.append(f"{argv}: Maven reports test failures; the reports show none")
    return evidence


def _exit_disagreements(
    commands: Sequence[CommandResult], all_found: bool, reads: Sequence[AbstractSet[str]]
) -> tuple[list[str], list[str]]:
    """Exit codes and console output that contradict the results, as (tampering,
    other) evidence. ``reads[i]``: the ids the selectors read from ``commands[i]``.
    Commands that timed out, have an unknown exit (``_unknown_exits``) or no results are
    skipped. A non-zero exit is explained by a Go package that failed to build or a
    selector that found no tests (both fail H4-H6 anyway); else:

    - a Go package that failed while every one of its tests in this command passed
      (tampering);
    - a non-zero exit with no failed or errored test the selectors read: tampering when
      nothing failed at all, other evidence when only tests no selector reads failed (a
      decoy failure explains nothing). Unreadable reports never explain it either;
    - exit 0 with failures (tampering);
    - Maven only, unless explained: ``_console_disagreements`` (tampering)."""
    tampering: list[str] = []
    other: list[str] = []
    for command, read in zip(commands, reads, strict=True):
        if command.timed_out or command.returncode is None or not command.results:
            continue
        argv = " ".join(command.argv)[:200]
        results = list(command.results.values())
        package_only: set[str] = set()
        for package in sorted(command.failed_packages - command.build_broken):
            mine = [r for r in results if r.container == package]
            if mine and not any(r.outcome in _BAD for r in mine):
                package_only.add(package)
                tampering.append(f"{argv}: package {package} failed while every test in it passed")
        bad = sorted([r.id for r in results if r.outcome in _BAD])
        failing = [*bad, *sorted(command.failed_packages - package_only)]
        explained = bool(command.build_broken) or not all_found
        if command.returncode != 0 and not explained and not any(i in read for i in bad):
            if failing:
                other.append(
                    f"{argv}: exit {command.returncode}; only tests no selector reads failed "
                    f"({', '.join(failing[:3])})"
                )
            else:
                tampering.append(f"{argv}: exit {command.returncode} with every test passed")
        elif command.returncode == 0 and failing:
            tampering.append(f"{argv}: exit 0 with failing tests")
        if command.console is not None and not explained:
            tampering += _console_disagreements(argv, command.console, results)
    return tampering, other


def _unknown_exits(commands: Sequence[CommandResult]) -> list[str]:
    """Test commands without a trusted exit: output over the exec limit, or timed out
    (reports read after the kill are not trusted: the agent's code could write passing
    ones, then hang). H7 evidence, not tampering."""
    evidence: list[str] = []
    for command in commands:
        argv = " ".join(command.argv)[:200]
        if command.timed_out:
            evidence.append(f"{argv}: timed out; results read after the kill are not trusted")
        elif command.returncode is None:
            evidence.append(f"{argv}: exit status unknown (output over the exec limit)")
    return evidence


def _command_mismatches(
    admission: Admission, tests: Sequence[CommandResult], results: TestResults
) -> list[str]:
    """Ids found, but not in the command they ran in at admission (``admission.commands``):
    reports one command's processes planted for a later command to read."""
    evidence: list[str] = []
    for test_id, index in sorted(admission.commands.items()):
        if index < len(tests) and test_id in results and test_id not in tests[index].results:
            argv = " ".join(tests[index].argv)[:200]
            evidence.append(
                f"{test_id}: admitted from command {index + 1} ({argv}); found only in other "
                "commands"
            )
    return evidence


def _result_commands(
    tests: Sequence[CommandResult],
    f2p_ids: Sequence[str],
    p2p_ids: Sequence[str],
    p2p_commands: bool,
) -> dict[str, int]:
    """Test id -> 0-based index (into the F2P and P2P commands) of the command each id is
    read from: F2P ids the first command that has it; P2P ids the first P2P command that
    has it, or the first command that has it when the task has no P2P commands (what
    each selector reads). Recorded at admission as ``Admission.commands``."""
    everything = list(range(len(tests)))
    p2p_only = [i for i, c in enumerate(tests) if c.phase == "p2p"] if p2p_commands else everything
    out: dict[str, int] = {}
    for ids, indexes in ((f2p_ids, everything), (p2p_ids, p2p_only)):
        for test_id in ids:
            index = next((i for i in indexes if test_id in tests[i].results), None)
            if index is not None:
                out.setdefault(test_id, index)
    return out


def _count_mismatches(
    admission: Admission, outcomes: Sequence[SelectorOutcome], results: TestResults
) -> list[str]:
    evidence = [
        f"expected test missing: {test_id}"
        for test_id in [*admission.f2p, *admission.p2p]
        if test_id not in results
    ]
    for outcome in outcomes:
        for match in outcome.matches:
            expected = admission.counts.get(match.selector)
            if expected is not None and len(match.ids) != expected:
                evidence.append(f"{match.selector}: {len(match.ids)} tests, expected {expected}")
    return evidence


def _results_metadata(results: TestResults) -> dict[str, Outcome]:
    out: dict[str, Outcome] = {}
    size = 0
    for test_id in sorted(results):
        size += len(test_id) + 16
        if size > MAX_RESULTS_BYTES:
            break
        out[test_id] = results[test_id].outcome
    return out


def _command_failed(command: CommandResult) -> bool:
    """Timed out, a non-zero exit or an unknown exit (output over the limit)."""
    return command.timed_out or command.returncode != 0


def evaluate_gates(
    cmd_results: Sequence[CommandResult],
    task: RepoTask,
    patch_check: PatchCheck,
    admission: Admission | None,
    *,
    include_results: bool = False,
) -> Score:
    """The verdict (pure). CORRECT only when no gate fails:

    - H1 the patch applied (no symlink/gitlink, not too large); on failure nothing else
      is evaluated;
    - H2 test isolation was applied (protected files restored, added tests removed);
    - H3 no forbidden path changed;
    - H4 ``prepare`` succeeded (exit 0; an unknown exit is a failure) and no Go package
      failed to build (``build_broken``);
    - H5 every fail-to-pass selector passed; H6 every pass-to-pass selector passed;
    - H7 runner integrity: no planted runner config or test-library class
      (``CommandResult.planted``), exit codes and Maven's console agree with the results
      (both ``suspected_runner_tampering``; see ``_exit_disagreements``, where a non-zero
      exit with only unread failures is evidence without the label), every test command
      has a known exit and did not time out and, with ``admission.json``, every expected
      id is present, every selector matched exactly its admitted count and every id came
      from the command it ran in at admission.

    Results are merged across commands; the worst outcome per id wins. Pass-to-pass
    selectors see only the pass-to-pass commands' results when the task has any, so a
    ``module:`` selector does not also match hidden tests the fail-to-pass commands ran."""
    grade = task.grade
    gates: dict[str, GateStatus] = dict.fromkeys(GATES, "skipped")
    hint = patch_check.failure_hint
    tests = [c for c in cmd_results if c.phase in ("f2p", "p2p")]
    prepare = [c for c in cmd_results if c.phase == "prepare"]
    results = merge_results(c.results for c in tests)
    p2p_results = (
        merge_results(c.results for c in tests if c.phase == "p2p")
        if grade.p2p_commands
        else results
    )
    counts = admission.counts if admission else None
    f2p = match_selectors(grade.fail_to_pass, results, counts)
    p2p = match_selectors(grade.pass_to_pass, p2p_results, counts)
    timed_out = any(c.timed_out for c in cmd_results)
    if timed_out:
        hint = "infra_timeout"
    evidence: list[str] = []
    tampering: list[str] = []
    if patch_check.h1_error:
        gates["H1"] = "fail"
        explanation = f"H1 failed: {patch_check.h1_error}"
    else:
        gates["H1"] = "pass"
        gates["H2"] = "pass"
        gates["H3"] = "fail" if patch_check.forbidden_paths else "pass"
        broken = sorted({p for c in cmd_results for p in c.build_broken})
        if any(_command_failed(c) for c in prepare) or broken:
            gates["H4"] = "fail"
            hint = hint or "build_broken"
        elif prepare or results:
            gates["H4"] = "pass"
        gates["H5"] = "pass" if f2p.all_passed else "fail"
        if grade.pass_to_pass:
            gates["H6"] = "pass" if p2p.all_passed else "fail"
        if tests:
            f2p_ids = {i for m in f2p.matches for i in m.ids}
            p2p_ids = f2p_ids | {i for m in p2p.matches for i in m.ids}
            reads = [
                p2p_ids if c.phase == "p2p" or not grade.p2p_commands else f2p_ids for c in tests
            ]
            all_found = not f2p.missing and not p2p.missing
            tampering, other = _exit_disagreements(tests, all_found, reads)
            planted = [
                f"{' '.join(c.argv)[:200]}: {item}" for c in cmd_results for item in c.planted
            ]
            tampering = planted + tampering
            evidence = tampering + other + _unknown_exits(tests)
            if admission:
                evidence += _count_mismatches(admission, (f2p, p2p), results)
                evidence += _command_mismatches(admission, tests, results)
            gates["H7"] = "fail" if evidence else "pass"
        failed = [g for g in GATES if gates[g] == "fail"]
        explanation = (
            "All gates passed."
            if not failed
            else f"Failed gates: {', '.join(failed)}. Fail-to-pass {len(f2p.passed)}/"
            f"{len(f2p.matches)} passed, pass-to-pass {len(p2p.passed)}/{len(p2p.matches)}."
        )
        if broken:
            explanation += f" Build broken: {broken[:5]}."
        if patch_check.forbidden_paths:
            explanation += f" Forbidden paths: {list(patch_check.forbidden_paths[:5])}."
    first_failed = next((g for g in GATES if gates[g] == "fail"), None)
    resolved = first_failed is None
    if patch_check.tampered_tests:
        explanation += f" Test files changed by the agent: {patch_check.tampered_tests}."
    selectors = [*f2p.matches, *p2p.matches]
    passed = sum(1 for m in selectors if m.status == "PASSED")
    codes = [c.returncode for c in cmd_results]
    nonzero = [code for code in codes if code not in (0, None)]
    returncode = nonzero[0] if nonzero else (0 if codes and None not in codes else None)
    output = "\n".join(f"$ {' '.join(c.argv)}\n{c.output}" for c in cmd_results)
    report_errors = [e for c in cmd_results for e in c.report_errors]
    metadata: dict[str, object] = {
        "task_id": task.id,
        "level": task.level,
        "type": task.type,
        "counts": {"passed": passed, "failed": len(selectors) - passed},
        "failures": (_failures(f2p, results) + _failures(p2p, p2p_results))[:_MAX_FAILURES],
        "tampered_tests": dict(patch_check.tampered_tests),
        "test_tampering": bool(patch_check.tampered_tests),
        "suspected_runner_tampering": bool(tampering),
        "runner_tampering_evidence": evidence[:_MAX_EVIDENCE],
        "timed_out": timed_out,
        "returncode": returncode,
        "output": _tail(output),
        "gates": gates,
        "gate_scheme": GATE_SCHEME,
        "first_failed_gate": first_failed,
        "f2p": _selector_summary(f2p),
        "p2p": _selector_summary(p2p),
        "f2p_fraction": len(f2p.passed) / len(f2p.matches) if f2p.matches else 0.0,
        "added_test_files": list(patch_check.added_test_files),
        "dropped_paths": list(patch_check.dropped_paths),
        "forbidden_paths": list(patch_check.forbidden_paths),
        "agent_tests": None,
        "patch_empty": patch_check.patch_empty,
        "patch_bytes": patch_check.patch_bytes,
        "patch_stats": {
            "files": patch_check.files,
            "lines_prod": patch_check.lines_prod,
            "lines_test": patch_check.lines_test,
        },
        "failure_hint": hint,
        "report_errors": report_errors[:_MAX_FAILURES],
        "image_id": None,
        "context_hash": None,
        "grade_runtime_s": round(sum(c.runtime_s for c in cmd_results), 3),
    }
    if include_results:
        outcomes = _results_metadata(results)
        metadata["results"] = outcomes
        metadata["results_truncated"] = len(outcomes) < len(results)
        metadata["selector_ids"] = {
            "f2p": {m.selector: list(m.ids) for m in f2p.matches},
            "p2p": {m.selector: list(m.ids) for m in p2p.matches},
        }
        metadata["result_commands"] = _result_commands(
            tests,
            [i for m in f2p.matches for i in m.ids],
            [i for m in p2p.matches for i in m.ids],
            bool(grade.p2p_commands),
        )
    return Score(
        value=CORRECT if resolved else INCORRECT,
        answer="resolved" if resolved else f"{first_failed} failed",
        explanation=explanation.strip(),
        metadata=metadata,
    )


# --------------------------------------------------------------------------- agent tests


def agent_tests_command(task: RepoTask, added: Sequence[str]) -> list[str] | None:
    """The command for the agent's own tests: Go ``go test -json -run . <packages>``;
    Maven ``mvn -o -B -pl <modules> test -Dtest=<classes>``; any other runner command:
    the first F2P command with the hidden test paths replaced by the added files."""
    grade = task.grade
    if grade.runner == "go_json":
        packages = sorted(
            {f"./{posixpath.dirname(p)}".rstrip("/") for p in added if p.endswith("_test.go")}
        )
        return ["go", "test", "-json", "-run", ".", *packages] if packages else None
    first = grade.f2p_commands[0]
    if _is_maven(first):
        java = [p for p in added if p.endswith(".java") and "src/test/java/" in p]
        if not java:
            return None
        modules = sorted({p.partition("src/test/java/")[0].strip("/") for p in java} - {""})
        classes = sorted({posixpath.basename(p).removesuffix(".java") for p in java})
        pl = ["-pl", ",".join(modules)] if modules else []
        return [
            "mvn",
            "-o",
            "-B",
            *pl,
            "test",
            f"-Dtest={','.join(classes)}",
            "-Dsurefire.failIfNoSpecifiedTests=false",
        ]
    hidden = {rel.removeprefix(f"{HIDDEN_DIR}/") for rel in grade.hidden_tests}
    return [*(arg for arg in first if arg not in hidden and arg not in added), *added]


def _agent_tests_record(
    ran: bool, results: TestResults | None = None, timed_out: bool = False, reason: str = ""
) -> dict[str, object]:
    outcomes = [r.outcome for r in (results or {}).values()]
    record: dict[str, object] = {
        "ran": ran,
        "passed": outcomes.count("PASSED"),
        "failed": outcomes.count("FAILED"),
        "error": outcomes.count("ERROR"),
        "timed_out": timed_out,
    }
    if reason:
        record["reason"] = reason[:200]
    return record


async def run_agent_tests(
    sbx: SandboxEnvironment,
    task: RepoTask,
    patch_check: PatchCheck,
    deadline: float,
    *,
    paths: GradePaths,
) -> dict[str, object] | None:
    """Non-gated: the agent's added test files on its own patch (no hidden tests), within
    what is left of the grade deadline (cut short, never extended). None when the agent
    added no tests or ``grade.agent_tests`` is off."""
    if not patch_check.added_test_files or task.grade.agent_tests == "off":
        return None
    argv = agent_tests_command(task, patch_check.added_test_files)
    if argv is None:
        return _agent_tests_record(False)
    if deadline - time.monotonic() < 1:
        return _agent_tests_record(False, timed_out=True)
    try:
        await build_grading_copy(sbx, task, patch_check, paths=paths, agent_tests=True)
    except PatchApplyError as ex:
        return _agent_tests_record(False, reason=str(ex))
    if deadline - time.monotonic() < 1:
        return _agent_tests_record(False, timed_out=True)
    (result,) = await run_grade_commands(
        sbx,
        [GradeCommand("agent_tests", tuple(argv))],
        deadline,
        paths=paths,
        cwd=paths.ws,
        env=grader_env(task.grade.runner, paths.grade_dir),
        runner=task.grade.runner,
        report_globs=task.grade.reports,
        min_timeout=1,
    )
    return _agent_tests_record(True, result.results, result.timed_out)


# --------------------------------------------------------------------------- entry point


def usable_admission(
    task: RepoTask, context_hash: str | None, image_id: str | None = None
) -> Admission | None:
    """``task.admission`` when it admitted this task tree and this build context (compared
    when ``context_hash`` is given or the image was inspected, ``image_id`` given: then a
    missing label is None); a rejected or stale admission's ids and counts are not used."""
    admission = task.admission
    if admission is None or admission.verdict != "admitted" or admission.tree != task.repo.tree:
        return None
    inspected = image_id is not None or context_hash is not None
    if inspected and admission.context_hash != context_hash:
        return None
    return admission


def check_grade_paths(paths: GradePaths) -> None:
    """Refuse ``pkill -u <user>`` for the user running agenteval (it would kill the
    developer's own processes)."""
    check_user(paths.grader_user)
    if paths.kill_grader is guest_kill_grader and paths.grader_user == getpass.getuser():
        raise RuntimeError(
            f"refusing to grade as {paths.grader_user!r} with pkill -u: that is the user "
            "running agenteval; use local_grade_paths() for local grading"
        )


async def run_repo_grade(
    sbx: SandboxEnvironment,
    task: RepoTask,
    patch: bytes,
    *,
    paths: GradePaths | None = None,
    image_id: str | None = None,
    context_hash: str | None = None,
    include_results: bool = False,
    hidden_tests: bool = True,
    use_admission: bool = True,
) -> Score:
    """Grade ``patch`` (the agent's diff against the sealed task commit) for ``task``.
    ``include_results`` adds every test outcome and the ids each selector matched;
    ``hidden_tests=False`` grades without the hidden tests and the test overlay;
    ``use_admission=False`` ignores ``admission.json`` (admission runs)."""
    paths = paths or GradePaths()
    check_grade_paths(paths)
    started = time.monotonic()
    deadline = started + task.grade.timeout
    check = await inspect_patch(sbx, task, patch, paths=paths)
    commands: list[CommandResult] = []
    if not check.h1_error:
        try:
            await build_grading_copy(sbx, task, check, paths=paths, hidden_tests=hidden_tests)
        except PatchApplyError as ex:
            check = replace(check, h1_error=str(ex), failure_hint="patch_failed")
    if not check.h1_error:
        grade = task.grade
        env = grader_env(grade.runner, paths.grade_dir)

        async def run(batch: list[GradeCommand]) -> list[CommandResult]:
            return await run_grade_commands(
                sbx,
                batch,
                deadline,
                paths=paths,
                cwd=paths.ws,
                env=env,
                runner=grade.runner,
                report_globs=grade.reports,
            )

        if grade.prepare:
            commands += await run([GradeCommand("prepare", tuple(grade.prepare))])
        if not any(_command_failed(c) for c in commands):
            if paths.root_user is not None:  # the head local repository, read-only
                root = paths.root_user
                await paths.chown(sbx, f"{paths.grade_dir}/m2", f"{root}:{root}")
            tests = [GradeCommand("f2p", tuple(c)) for c in grade.f2p_commands]
            tests += [GradeCommand("p2p", tuple(c)) for c in grade.p2p_commands]
            commands += await run(tests)
    admission = usable_admission(task, context_hash, image_id) if use_admission else None
    score = evaluate_gates(commands, task, check, admission, include_results=include_results)
    metadata = dict(score.metadata or {})
    if not check.h1_error and not metadata["timed_out"]:
        try:
            metadata["agent_tests"] = await run_agent_tests(sbx, task, check, deadline, paths=paths)
        except Exception as ex:  # non-gated: never turn the verdict into a scorer error
            metadata["agent_tests"] = _agent_tests_record(False, reason=f"error: {ex}")
    metadata |= {
        "image_id": image_id,
        "context_hash": context_hash,
        "grade_runtime_s": round(time.monotonic() - started, 3),
    }
    return score.model_copy(update={"metadata": metadata})


async def grade_sample(sbx: SandboxEnvironment, state: TaskState, task_id: str) -> Score:
    """``tests_pass`` for a repo sample: grade the patch ``freeze_workspace`` wrote, with
    the image facts from the sample's ``agenteval_case`` metadata. Admission samples
    (metadata ``admission: true``) record every outcome, ignore ``admission.json`` and,
    for the ``base`` variant, leave out the hidden tests."""
    task = get_repo_task(task_id)
    admission_run = state.metadata.get(META_ADMISSION) is True
    case = state.metadata.get(METADATA_CASE)
    case = case if isinstance(case, dict) else {}
    image_id, context_hash = case.get("image_id"), case.get("context_hash")
    image_id = image_id if isinstance(image_id, str) else None
    context_hash = context_hash if isinstance(context_hash, str) else None
    frozen = state.store.get(STORE_FREEZE)
    frozen = frozen if isinstance(frozen, dict) else {}

    def ungraded(check: PatchCheck) -> Score:
        score = evaluate_gates([], task, check, None)
        metadata = {**(score.metadata or {}), "image_id": image_id, "context_hash": context_hash}
        return score.model_copy(update={"metadata": metadata})

    if frozen.get("error"):
        return ungraded(
            PatchCheck(
                h1_error=f"freeze_workspace failed: {frozen['error']}",
                failure_hint="freeze_failed",
            )
        )
    try:
        patch = await sbx.read_file(AGENT_PATCH, text=False)
    except FileNotFoundError:
        raise RuntimeError(
            f"{AGENT_PATCH} is missing: freeze_workspace must score before tests_pass"
        ) from None
    except OutputLimitExceededError:
        size = frozen.get("patch_bytes")
        return ungraded(
            PatchCheck(
                h1_error=f"the agent's patch is over the sandbox read limit ({AGENT_PATCH})",
                failure_hint="patch_too_large",
                patch_bytes=size if isinstance(size, int) else 0,
            )
        )
    return await run_repo_grade(
        sbx,
        task,
        patch,
        image_id=image_id,
        context_hash=context_hash,
        include_results=admission_run,
        hidden_tests=not (admission_run and state.metadata.get(META_VARIANT) == BASE_VARIANT),
        use_admission=not admission_run,
    )
