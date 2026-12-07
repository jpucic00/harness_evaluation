"""Mode claude-reviews: the agent (Qwen in OpenCode) does the task, a second model reviews
its changes.

Two layers make sure the code is reviewed, and no code is reviewed twice:

- instruction layer: the agent gets ``request_review`` (MCP server ``reviewer``, a host-side
  Inspect tool reached through the model bridge) and is told to call it before finishing;
- hook layer (``opencode.run_agent``): when the agent finishes with code no review has
  seen, the harness runs the review itself and, if the reviewer asks for changes, hands
  the findings back to the agent in the same OpenCode session (``--continue``).

Each review snapshots the work tree as a git tree, as root and outside the agent's reach:
the sealed task commit (``pristine.git``) or else the workspace's own repository is the git
directory, with a root-only temporary index and object directory (``REVIEW_DIR``), so the
agent's repository is never written. The first review sees the diff against the task
commit; a follow-up sees only the diff since the last reviewed tree, plus the previous
findings. Code that was already reviewed is never sent again. At most
``Reviewer.max_reviews`` reviews per sample.

The reviewer is a plain text model (e.g. ``claude-cli/claude-sonnet-5-5``, run on the Claude
Code in the cell's environment): it gets the ticket the agent got, the developer's answers to
the agent's questions (ticket prompts), and the diff; no tools and nothing else from the
sandbox.
Its calls are model events of the reviewer model (role ``reviewer`` in the report). Every
review goes to the sample store (``STORE_REVIEW``).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from inspect_ai.agent import BridgedToolsSpec
from inspect_ai.model import ChatMessageSystem, ChatMessageUser, GenerateConfig, Model
from inspect_ai.solver import TaskState
from inspect_ai.tool import Tool, tool
from inspect_ai.util import SandboxEnvironment, sandbox, store

from agenteval.config import MatrixCell, Reviewer
from agenteval.constants import STATE_DIR, STORE_REVIEW
from agenteval.developer import developer_log, helper_model
from agenteval.providers.claude_cli import ClaudeCliError
from agenteval.scorers.freeze import exclude_pathspecs
from agenteval.scorers.repo_grade import GIT_BASE_ENV, GIT_ROOT, PRISTINE_GIT

SERVER_NAME = "reviewer"
TOOL_NAME = "request_review"
REVIEW_DIR = f"{STATE_DIR}/review"
"""Root-only: the reviews' temporary git index and object directory."""
GIT_TIMEOUT = 120
MAX_REVIEW_TOKENS = 8000
MAX_SUMMARY_CHARS = 4000
MAX_DEVELOPER_CHARS = 12000
"""Room for the developer's answers in a review prompt; the earliest are dropped first."""

Trigger = Literal["agent", "hook"]
Verdict = Literal["approve", "changes", "unknown"]

INSTRUCTIONS = """\
Code review: before you finish, call the `request_review` tool (MCP server `reviewer`) \
with a short summary of what you changed and why. A senior engineer reviews your changes \
and answers with a verdict and findings. If they ask for changes, address every finding, \
run the tests again and call `request_review` once more. Finish only when the review \
approves your changes or the review limit is reached."""

SYSTEM_PROMPT = """\
You are a senior engineer reviewing a colleague's change before it is merged. You get the \
ticket they worked on and their diff, and sometimes the questions they asked the ticket's \
author with the answers: those answers are part of the requirements. You cannot run \
anything or open other files: judge from the ticket, the answers and the diff.

Look for what would make the change wrong or incomplete: requirements of the ticket that \
are missed or misread, bugs, unhandled edge cases, broken existing behaviour, missing or \
wrong tests, and code that will not compile. Ignore style and naming unless they hide a \
bug. Do not ask for changes the ticket does not need.

Answer in this format:
VERDICT: APPROVE or VERDICT: CHANGES
then, for CHANGES, a numbered list of findings: each names the file (and method or line), \
what is wrong and what to do instead, in one to three sentences. Keep it short."""

_VERDICT = re.compile(r"VERDICT:\s*\**\s*(APPROVE|CHANGES)", re.IGNORECASE)


def parse_verdict(text: str) -> Verdict:
    """The reviewer's verdict: the first ``VERDICT:`` line, else ``unknown`` (treated as a
    request for changes, so the agent sees the text)."""
    match = _VERDICT.search(text)
    if match is None:
        return "unknown"
    return "approve" if match.group(1).upper() == "APPROVE" else "changes"


def git_env(git_dir: str, workspace: str, review_dir: str = REVIEW_DIR) -> dict[str, str]:
    return {
        **GIT_BASE_ENV,
        "GIT_DIR": git_dir,
        "GIT_WORK_TREE": workspace,
        "GIT_INDEX_FILE": f"{review_dir}/index",
        "GIT_OBJECT_DIRECTORY": f"{review_dir}/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": f"{git_dir}/objects",
    }


GIT = [*GIT_ROOT, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "--attr-source=HEAD"]
"""git as root on a work tree the agent controls: no hooks, fsmonitor, global or system
config, attributes from the commit (as ``freeze``)."""


def task_excludes(state: TaskState) -> tuple[str, ...]:
    """Untracked build outputs of a repo task's runner (left out of the snapshot)."""
    task_id = state.metadata.get("capability_task")
    if not isinstance(task_id, str):
        return ()
    from agenteval.cases import RUNNERS, get_repo_task

    try:
        return tuple(RUNNERS[get_repo_task(task_id).grade.runner].build_outputs)
    except KeyError:
        return ()


def review_prompt(
    ticket: str,
    diff: str,
    *,
    summary: str | None,
    previous: list[dict[str, Any]],
    truncated: bool,
    answers: Sequence[dict[str, Any]] = (),
) -> str:
    parts = [f"<ticket>\n{ticket.strip()}\n</ticket>"]
    qa = developer_answers(answers)
    if qa:
        parts.append(
            "The engineer asked the ticket's author these questions; the answers are part of "
            f"the requirements:\n<developer_answers>\n{qa}\n</developer_answers>"
        )
    if summary:
        parts.append(f"<author_summary>\n{summary.strip()}\n</author_summary>")
    if previous:
        last = previous[-1]
        parts.append(
            "This is a follow-up review. Your previous review:\n"
            f"<previous_review>\n{str(last.get('review') or '').strip()}\n</previous_review>\n"
            "The diff below shows only the changes made since then. Check that the new "
            "changes are correct and that your previous findings were addressed."
        )
    note = "\n(The diff was cut at the size limit; review what is shown.)" if truncated else ""
    parts.append(f"<diff>\n{diff}\n</diff>{note}")
    return "\n\n".join(parts)


def developer_answers(entries: Sequence[dict[str, Any]], limit: int = MAX_DEVELOPER_CHARS) -> str:
    """The answered developer questions as Q/A text, the latest kept when over ``limit``."""
    blocks = [
        f"Q: {str(e.get('question', '')).strip()}\nA: {str(e.get('answer', '')).strip()}"
        for e in entries
        if e.get("answered")
    ]
    kept: list[str] = []
    size = 0
    for block in reversed(blocks):
        size += len(block) + 2
        if size > limit:
            break
        kept.append(block)
    return "\n\n".join(reversed(kept))


@dataclass
class ReviewSession:
    """One sample's reviews (see the module docstring). Not safe for concurrent use:
    ``review`` holds a lock."""

    reviewer: Reviewer
    model: Model
    ticket: str
    workspace: str
    excludes: tuple[str, ...] = ()
    sbox: SandboxEnvironment | None = None
    review_dir: str = REVIEW_DIR
    git_dirs: tuple[str, ...] | None = None
    """Git directories to diff with, first found wins (default: the sealed task commit,
    then the workspace's own repository)."""
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _git_dir: str | None = None
    _base_tree: str | None = None

    # ------------------------------------------------------------------ store

    @staticmethod
    def log() -> list[dict[str, Any]]:
        entries: object = store().get(STORE_REVIEW, [])
        return list(entries) if isinstance(entries, list) else []

    @staticmethod
    def _append(entry: dict[str, Any]) -> None:
        log = ReviewSession.log()
        log.append(entry)
        store().set(STORE_REVIEW, log)

    def reviews(self) -> list[dict[str, Any]]:
        return [e for e in self.log() if e.get("event") == "review"]

    def last_tree(self) -> str | None:
        reviews = self.reviews()
        return str(reviews[-1]["tree"]) if reviews else None

    def last_verdict(self) -> Verdict | None:
        reviews = self.reviews()
        return reviews[-1].get("verdict") if reviews else None

    # ------------------------------------------------------------------ git

    def _sandbox(self) -> SandboxEnvironment:
        return self.sbox or sandbox()

    async def _git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        assert self._git_dir is not None
        result = await self._sandbox().exec(
            [*GIT, *args],
            env=git_env(self._git_dir, self.workspace, self.review_dir),
            user="root",
            timeout=GIT_TIMEOUT,
        )
        if result.returncode not in ok:
            detail = (result.stderr or result.stdout).strip()[-500:]
            raise RuntimeError(f"review: git {' '.join(args[:3])} failed: {detail}")
        return result.stdout

    async def start(self) -> None:
        """Snapshot the work tree before the agent starts: the base of the first review
        (files that were there already, tracked or not, are not the agent's change). A
        failure is recorded and leaves the session without reviews."""
        try:
            await self._prepare()
            self._base_tree = await self.snapshot()
        except RuntimeError as error:
            self._git_dir = None
            self._append({"event": "skipped", "trigger": "start", "reason": str(error)})

    async def _prepare(self) -> None:
        if self._git_dir is not None:
            return
        sbox = self._sandbox()
        candidates = self.git_dirs or (PRISTINE_GIT, f"{self.workspace.rstrip('/')}/.git")
        for git_dir in candidates:
            found = await sbox.exec(["test", "-d", f"{git_dir}/objects"], user="root")
            if found.success:
                self._git_dir = git_dir
                break
        else:
            raise RuntimeError("review: the workspace has no git repository to diff against")
        await sbox.exec(["rm", "-rf", "--", self.review_dir], user="root")
        made = await sbox.exec(
            ["install", "-d", "-m", "0700", f"{self.review_dir}/objects"], user="root"
        )
        if not made.success:
            raise RuntimeError(f"review: cannot create {self.review_dir}: {made.stderr.strip()}")

    async def snapshot(self) -> str:
        """Tree hash of the work tree now (build outputs left out)."""
        if self._git_dir is None:
            raise RuntimeError("review: no snapshot of the work tree before the agent started")
        await self._git("read-tree", "HEAD")
        specs = exclude_pathspecs(self.excludes)
        await self._git("add", "--ignore-errors", "-A", "--", ":/", *specs, ok=(0, 1))
        await self._git("add", "--ignore-errors", "-u", "--", ":/", ok=(0, 1))
        return (await self._git("write-tree")).strip()

    async def _diff(self, old: str, new: str) -> tuple[str, bool]:
        text = await self._git("diff", "--no-renames", "--no-color", old, new)
        limit = self.reviewer.max_diff_chars
        if len(text) > limit:
            return text[:limit], True
        return text, False

    # ------------------------------------------------------------------ review

    async def needs_review(self) -> bool:
        """The work tree differs from the start and from the last reviewed tree, and the
        review limit is not reached (``False`` when no snapshot can be taken)."""
        if self._git_dir is None or len(self.reviews()) >= self.reviewer.max_reviews:
            return False
        try:
            tree = await self.snapshot()
        except RuntimeError as error:
            self._append({"event": "skipped", "trigger": "hook", "reason": str(error)})
            return False
        return tree != self._base_tree and tree != self.last_tree()

    async def review(
        self, trigger: Trigger, summary: str | None = None
    ) -> tuple[str, Verdict | None]:
        """Review the code as it is now: ``(text for the agent, verdict)``. The verdict is
        ``None`` when no review ran (no changes, nothing new, the limit)."""
        async with self._lock:
            return await self._review(trigger, summary)

    async def _review(self, trigger: Trigger, summary: str | None) -> tuple[str, Verdict | None]:
        summary = (summary or "").strip()[:MAX_SUMMARY_CHARS] or None
        reviews = self.reviews()
        try:
            tree = await self.snapshot()
        except RuntimeError as error:
            self._append({"event": "skipped", "trigger": trigger, "reason": str(error)})
            return f"The review is unavailable ({error}). Finish without it.", None
        last = self.last_tree()
        if tree == self._base_tree:
            self._append({"event": "skipped", "trigger": trigger, "reason": "no_changes"})
            return "There are no changes to review yet: make the change first.", None
        if tree == last:
            self._append({"event": "skipped", "trigger": trigger, "reason": "already_reviewed"})
            verdict = self.last_verdict()
            if verdict == "approve":
                return "This code was already reviewed and approved. You can finish.", None
            return (
                "Nothing changed since the last review, so its findings still stand:\n\n"
                f"{reviews[-1].get('review', '')}",
                None,
            )
        if len(reviews) >= self.reviewer.max_reviews:
            self._append({"event": "skipped", "trigger": trigger, "reason": "max_reviews"})
            return (
                f"The review limit ({self.reviewer.max_reviews}) is reached. Finish when the "
                "tests pass.",
                None,
            )
        assert self._base_tree is not None
        old = last or self._base_tree
        diff, truncated = await self._diff(old, tree)
        answers = developer_log()
        prompt = review_prompt(
            self.ticket,
            diff,
            summary=summary,
            previous=reviews,
            truncated=truncated,
            answers=answers,
        )
        try:
            output = await self.model.generate(
                [ChatMessageSystem(content=SYSTEM_PROMPT), ChatMessageUser(content=prompt)],
                config=GenerateConfig(max_tokens=MAX_REVIEW_TOKENS),
            )
        except ClaudeCliError as error:
            if error.kind not in ("error", "api_error"):
                raise  # plan limit, refused login: the run stops
            self._append({"event": "skipped", "trigger": trigger, "reason": "reviewer_error"})
            return "The review is unavailable right now. Finish when the tests pass.", None
        text = output.completion.strip() or "VERDICT: APPROVE\n(The reviewer gave no findings.)"
        verdict = parse_verdict(text)
        self._append(
            {
                "event": "review",
                "trigger": trigger,
                "number": len(reviews) + 1,
                "tree": tree,
                "from_tree": old,
                "follow_up": bool(reviews),
                "diff_chars": len(diff),
                "truncated": truncated,
                "developer_answers": sum(1 for e in answers if e.get("answered")),
                "summary": summary,
                "verdict": verdict,
                "review": text,
            }
        )
        return text, verdict


def review_session(cell: MatrixCell, state: TaskState) -> ReviewSession | None:
    """The cell's review session (mode claude-reviews); ``None`` for a harness without a
    reviewer."""
    reviewer = cell.harness.reviewer
    if reviewer is None:
        return None
    if cell.reviewer_model is None:
        raise ValueError(f"{cell.task_name}: harness reviewer has no resolved model")
    return ReviewSession(
        reviewer=reviewer,
        model=helper_model(cell, cell.reviewer_model),
        ticket=state.input_text,
        workspace=cell.environment.workspace,
        excludes=task_excludes(state),
    )


def review_bridge(session: ReviewSession | None) -> list[BridgedToolsSpec]:
    """The ``reviewer`` MCP server (empty without a session)."""
    if session is None:
        return []
    return [BridgedToolsSpec(name=SERVER_NAME, tools=[request_review(session)])]


def findings_message(text: str) -> str:
    """The hook's follow-up prompt to the agent after a review that asks for changes."""
    return (
        "Code review of your changes (requested automatically because you finished "
        "without a review of the current code):\n\n"
        f"{text}\n\n"
        "Address every finding, run the tests again, then call `request_review` and "
        "finish once the review approves."
    )


@tool
def request_review(session: ReviewSession) -> Tool:
    async def execute(summary: str) -> str:
        """Ask a senior engineer to review your current changes before you finish.

        The reviewer sees the ticket and the diff of your changes (only the new changes
        on a follow-up review) and answers with a verdict and findings.

        Args:
            summary: What you changed and why, in a few sentences.
        """
        text, _ = await session.review("agent", summary)
        return text

    return execute
