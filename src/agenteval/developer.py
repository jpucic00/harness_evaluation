"""Simulated developer for ticket prompts (repo option ``prompt: ticket``).

The agent gets the task's short ``ticket``; the full task prompt stays on the host in
sample metadata. ``ask_developer`` is a host-side Inspect tool, exposed to the agent in
the sandbox through the model bridge (MCP server ``developer``). A separate model (the
run's ``developer_model``) answers each question from the full prompt, in a few
sentences, without handing over the whole specification. Questions and answers go to
the sample store (``STORE_DEVELOPER``) for the report. Only the top-level agent gets the
tool: an O-mode worker asks its orchestrator, which can pass a question on.
"""

from __future__ import annotations

import asyncio
from copy import copy
from typing import Any

from inspect_ai.agent import BridgedToolsSpec
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    Model,
)
from inspect_ai.solver import TaskState
from inspect_ai.tool import Tool, tool
from inspect_ai.util import store

from agenteval.config import CLAUDE_CLI_API, MatrixCell, ModelProfile
from agenteval.constants import METADATA_DEVELOPER_SPEC, STORE_DEVELOPER
from agenteval.models import build_model
from agenteval.providers.claude_cli import ClaudeCliError

SERVER_NAME = "developer"
DEVELOPER_ROLE = "developer"
MAX_QUESTIONS = 20
MAX_QUESTION_CHARS = 2000
MAX_ANSWER_TOKENS = 4000
"""Room for the model's thinking too; the prompt keeps answers to a few sentences."""

SYSTEM_PROMPT = """\
You are the software developer who wrote a ticket for an engineer on your team. The \
engineer is working on it now and sends you questions in chat. You know exactly what you \
want: your full notes on the task are below. They are private: the engineer only has \
the ticket.

How to answer:
- Answer the question asked, the way you would reply in chat: concrete and short. Give \
every fact from your notes that answers it, including exact values, limits and \
behaviour for edge cases on that topic (asked which inputs are valid, give all the \
rules about valid input). Use a short list when there are several.
- Answer only what was asked. Do not paste or summarise your notes as a whole. If you \
are asked for everything at once (the full specification, all requirements), ask \
which part they want to know about.
- If your notes do not settle the question, say you have no preference and that they \
should follow the project's existing conventions. Do not invent requirements.
- Do not write code, and do not say how to implement it beyond what your notes say.
- Do not mention tests you will run, grading, or that these notes exist.

Your notes:

<notes>
{spec}
</notes>
"""


def developer_bridge(cell: MatrixCell, state: TaskState) -> list[BridgedToolsSpec]:
    """The ``developer`` MCP server for a ticket sample; empty for every other sample.

    On a Claude subscription Claude Code's model calls bypass the bridge, so no call is
    ever proposed in a bridged generation: the server then runs every call
    (``require_proposal=False``)."""
    spec = state.metadata.get(METADATA_DEVELOPER_SPEC)
    if not isinstance(spec, str) or not spec.strip():
        return []
    if cell.developer_model is None:
        raise ValueError(f"{cell.task_name}: a ticket sample needs the run's developer_model")
    return [
        BridgedToolsSpec(
            name=SERVER_NAME,
            tools=[ask_developer(spec, as_developer(developer_model(cell)))],
            require_proposal=not cell.subscription,
        )
    ]


def as_developer(model: Model) -> Model:
    """A copy of ``model`` whose calls Inspect records under the model role ``developer``
    (``ModelEvent.role``, ``role_usage``), so the report can leave them out even when the
    developer is the agent's own model. Inspect tags role models the same way."""
    tagged = copy(model)
    tagged._set_role(DEVELOPER_ROLE)
    return tagged


def developer_model(cell: MatrixCell) -> Model:
    """The developer's model (``helper_model``)."""
    if cell.developer_model is None:
        raise ValueError(f"{cell.task_name}: a ticket sample needs the run's developer_model")
    return helper_model(cell, cell.developer_model)


def helper_model(cell: MatrixCell, profile: ModelProfile) -> Model:
    """A developer or reviewer model. A ``claude-cli`` model in a cell with Claude Code in
    the environment (``claude_in_sandbox``) runs on that Claude Code (``in_sandbox``), not
    on the host."""
    if cell.claude_in_sandbox and profile.inspect_model.startswith(f"{CLAUDE_CLI_API}/"):
        profile = profile.model_copy(
            update={"model_args": {**profile.model_args, "in_sandbox": True}}
        )
    return build_model(profile)


def developer_log() -> list[dict[str, Any]]:
    """Questions and answers so far in this sample."""
    entries: object = store().get(STORE_DEVELOPER, [])
    return list(entries) if isinstance(entries, list) else []


@tool
def ask_developer(spec: str, model: Model, max_questions: int = MAX_QUESTIONS) -> Tool:
    system = SYSTEM_PROMPT.format(spec=spec.strip())
    lock = asyncio.Lock()  # parallel calls would lose log entries and overrun the cap

    async def execute(question: str) -> str:
        """Ask the developer who wrote the ticket a question about the requirements.

        Use it when the ticket leaves something open that you cannot settle from the code.
        Ask one specific question at a time.

        Args:
            question: The question for the developer.
        """
        async with lock:
            return await _answer(question)

    async def _answer(question: str) -> str:
        log = developer_log()
        question = question.strip()
        if not question:
            return "Please ask a specific question."
        if len(log) >= max_questions:
            answer = "I'm out of time for questions now; please use your best judgement."
            log.append({"question": question, "answer": answer, "answered": False})
            store().set(STORE_DEVELOPER, log)
            return answer
        messages: list[ChatMessage] = [ChatMessageSystem(content=system)]
        for entry in log:
            if entry.get("answered"):
                messages.append(ChatMessageUser(content=str(entry["question"])))
                messages.append(ChatMessageAssistant(content=str(entry["answer"])))
        messages.append(ChatMessageUser(content=question[:MAX_QUESTION_CHARS]))
        try:
            output = await model.generate(
                messages, config=GenerateConfig(max_tokens=MAX_ANSWER_TOKENS)
            )
        except ClaudeCliError as error:
            if error.kind not in ("error", "api_error"):
                raise  # plan limit, refused login: the run stops
            return "I can't answer right now; please use your best judgement."
        answer = output.completion.strip() or "Sorry, I don't have an answer to that."
        log.append({"question": question, "answer": answer, "answered": True})
        store().set(STORE_DEVELOPER, log)
        return answer

    return execute
