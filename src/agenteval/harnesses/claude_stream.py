"""Records Claude Code's own model calls into Inspect, from its stream-json output.

On a Claude subscription, Claude Code calls api.anthropic.com itself, so Inspect never sees
its model calls. ``ClaudeStreamRecorder`` reads the stdout of ``claude -p --output-format
stream-json --verbose`` line by line and books each finished assistant message into the
active sample as if the call had gone through an Inspect model: usage under the synthetic
model (``subscription/<id>``) and Inspect's token and cost limit checks, then a
``ModelEvent`` with the message's text and tool calls. The report's cost, per-model and
orchestration numbers then work unchanged. ``finish()`` reconciles the booked usage with the
final ``result`` line and says how the run ended (``StreamOutcome``).

What the stream looks like (Claude Code 2.1.292, docs/plans/subscription-eval-runs.md 7a):

- One ``assistant`` line per content block. Fragments of one API response share
  ``message.id``; their blocks are merged and the last fragment's ``usage`` is kept. A
  message is booked at the first line that is not one of its fragments (its tools are
  running by then). A fragment that comes later still (a tool result or a parallel
  subagent's line came in between) is added to the booked message and its event.
- Per-message ``usage.output_tokens`` is a placeholder; input and cache tokens are exact.
  The ``result`` line's ``modelUsage`` (per model, subagents and helper calls included) has
  the true totals: ``finish()`` books the difference as one reconciliation record.
- Subagent lines carry ``parent_tool_use_id`` (their thread). They are booked, but only the
  main thread makes up ``messages``.
- Assistant lines from model ``<synthetic>`` are Claude Code's own error texts (no API call).
- Model ids are booked without a snapshot date or context suffix
  (``claude-sonnet-5-5-20261001`` and ``claude-sonnet-5-5[1m]`` are ``claude-sonnet-5-5``),
  so messages (``message.model``) and ``modelUsage`` keys land under one priced name.
- Without a ``result`` line (a time or cost limit, a crash), each booked message's output
  tokens are estimated from its content (``ESTIMATE_CHARS_PER_TOKEN``) and the difference is
  booked as an estimated remainder; ``usage_basis`` says which happened.
- The ``system/init`` line must come before any model call and report ``apiKeySource``
  ``none`` (the OAuth login, 2.1.292): anything else stops the run.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from inspect_ai.event import ModelEvent
from inspect_ai.log import transcript

# Inspect's per-call bookkeeping, mirrored from inspect_ai 0.3.281's private
# ``inspect_ai.model._model.record_and_check_model_usage``, which needs a ``Model``
# instance (the synthetic subscription model is never instantiated here) and prices cache
# writes with a single TTL. Every private name is imported here and nowhere else;
# tests/test_claude_stream.py::test_inspect_bookkeeping_is_pinned fails when Inspect's own
# function starts calling something this mirror does not.
from inspect_ai.log._samples import (
    set_active_sample_token_limit_usage,
    set_active_sample_total_cost,
    set_active_sample_total_tokens,
)
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    Content,
    ContentReasoning,
    ContentText,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.model._model import (
    compute_model_cost,
    model_usage_context_var,
    role_usage_context_var,
    sample_model_usage_context_var,
    sample_role_usage_context_var,
    sample_total_cost,
    sample_total_tokens,
    set_model_usage,
)
from inspect_ai.model._model_info import _get_model_info_direct
from inspect_ai.tool import ToolCall, ToolCallError
from inspect_ai.util._limit import (
    check_cost_limit,
    check_message_limit,
    check_token_limit,
    record_model_cost,
    record_model_usage,
    token_limit_usage,
)

OutcomeKind = Literal["ok", "auth_error", "rate_limited", "api_error", "no_result", "error"]
UsageBasis = Literal["result", "estimated", "stream"]

EVENT_SOURCE_METADATA = "agenteval_source"
"""``ModelEvent.metadata`` key naming where a synthetic event came from."""
EVENT_SOURCE = "claude-code-stream"
RECONCILIATION_METADATA = "agenteval_reconciliation"
"""``ModelEvent.metadata`` key set on the usage remainder booked by ``finish()``: usage the
stream's messages did not show (true output tokens, helper calls), not a model call.
``True`` for the result line's totals, ``"estimated"`` without a result line."""

SYNTHETIC_MODEL = "<synthetic>"
RAW_LINES_LIMIT = 20 * 1024 * 1024
"""Bytes of stdout kept in ``raw_lines``; beyond it the middle is dropped."""
SUBSCRIPTION_KEY_SOURCES = frozenset({"none"})
"""``system/init`` ``apiKeySource`` values of the OAuth login (2.1.292 reports ``none`` for a
token on a file descriptor). Any other value, or none at all, stops the run: it may be an
API key billed instead of the subscription."""
ESTIMATE_CHARS_PER_TOKEN = 4
"""Characters per output token when the result line is missing (a rough English/code mean)."""

_HIT_LIMIT = re.compile(r"You['’]ve hit your")
_NOT_LOGGED_IN = "Not logged in"
_TOKEN = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")
_SNAPSHOT = re.compile(r"-\d{8}$")
_CONTEXT = re.compile(r"\[[^\]]*\]$")
_MESSAGE_TEXT = 200


@dataclass
class StreamOutcome:
    """How a Claude Code run ended, from its stream."""

    kind: OutcomeKind
    is_error: bool
    """``kind != "ok"``."""
    resets_at: int | None
    """``resetsAt`` of a rejected ``rate_limit_event``, as Claude Code gave it."""
    limit_type: str | None
    """``rateLimitType`` of that event (``five_hour``, ``seven_day``, ...)."""
    session_id: str | None
    result: dict[str, object] | None
    """The final ``result`` line; ``None`` when the stream ended without one."""
    message: str
    """One line for logs and errors; token-like strings are redacted."""


@dataclass
class _Tally:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0

    def add(self, usage: ModelUsage, cache_write_1h: int) -> None:
        self.input += usage.input_tokens
        self.output += usage.output_tokens
        self.cache_read += usage.input_tokens_cache_read or 0
        self.cache_write += usage.input_tokens_cache_write or 0
        self.cache_write_1h += cache_write_1h


@dataclass
class _Pending:
    """An assistant message whose fragments are still arriving."""

    id: str
    thread: str | None
    model: str
    input: list[ChatMessage]
    blocks: list[dict[str, object]] = field(default_factory=list)
    usage: dict[str, object] = field(default_factory=dict)
    index: int | None = None
    """Position in the main thread's messages (``None`` for a subagent's message)."""


class ClaudeStreamRecorder:
    """Books Claude Code's stream-json output into the active Inspect sample.

    Call ``feed`` with every stdout line, in order, from the solver's own context (the
    sample's usage and limits are context variables), then ``finish`` once. ``feed`` raises
    Inspect's ``LimitExceededError`` when a booked message trips a token or cost limit; the
    caller then stops Claude Code and still calls ``finish``. ``stop_kind`` tells the caller
    to stop Claude Code early (wrong model or an API-key login, failed authentication, a
    plan limit).
    """

    def __init__(self, model_name: str, *, role: str | None = None, prompt: str | None = None):
        """``model_name``: the synthetic Inspect model (``subscription/<Claude model id>``);
        messages of other Claude models are booked as ``<provider>/<their id>``. ``role``:
        the Inspect model role to book role usage under (``None`` for the task model, as
        Inspect does). ``prompt``: the ``-p`` prompt, shown as the first call's input (Claude
        Code does not echo it)."""
        self._model_name = model_name
        provider, sep, expected = model_name.partition("/")
        self._provider = provider if sep else "subscription"
        self._expected = model_id(expected if sep else model_name)
        self._role = role
        self._pending: _Pending | None = None
        self._inbox: dict[str | None, list[ChatMessage]] = {}
        if prompt:
            self._inbox[None] = [ChatMessageUser(content=prompt)]
        self._done: set[str] = set()
        self._init_seen = False
        self._estimated = False
        self._completed: list[tuple[str, _Pending, int]] = []
        """Booked messages: (model name, message, output tokens booked for it)."""
        self._last_done: dict[str | None, tuple[_Pending, ModelEvent | None]] = {}
        """Per thread, the message booked last and its event (for late fragments)."""
        self._messages: list[ChatMessage] = []
        self._tool_names: dict[str, str] = {}
        self._booked: dict[str, _Tally] = {}
        self._anonymous = 0
        self._session_id: str | None = None
        self._result: dict[str, object] | None = None
        self._fatal: str | None = None
        self._auth_failed = False
        self._rate_limited = False
        self._retried_429 = False
        self._resets_at: int | None = None
        self._limit_type: str | None = None
        self._assistant_errors: list[str] = []
        self._outcome: StreamOutcome | None = None
        self.notes: list[str] = []
        """Things worth a warning: unreadable lines, plan-limit warnings, usage the
        result line does not explain."""
        self._head: list[str] = []
        self._head_bytes = 0
        self._tail: deque[tuple[str, int]] = deque()
        self._tail_bytes = 0
        self._dropped = 0
        self._dropped_bytes = 0

    # ------------------------------------------------------------------ public API

    def feed(self, line: str) -> None:
        """Read one stdout line. Lines that are not stream-json are kept raw and skipped."""
        self._keep_raw(line)
        text = line.strip()
        if not text:
            return
        try:
            data = json.loads(text)
        except ValueError:
            self._note("a stdout line is not JSON")
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        try:
            if kind == "assistant":
                self._on_assistant(data)
                return
            if kind == "user":
                self._on_user(data)
            elif kind == "system":
                self._on_system(data)
            elif kind == "rate_limit_event":
                self._on_rate_limit(data)
            elif kind == "result":
                self._on_result(data)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            self._note(f"unreadable {kind} line ({type(error).__name__})")
        # any other line ends the open message (its tools are running, or the run ended)
        if self._pending is not None:
            pending, self._pending = self._pending, None
            self._complete(pending, check=True)

    def finish(self) -> StreamOutcome:
        """Book the messages still open and the remainder the ``result`` line shows, then
        classify the run. Limits are not checked here, so the outcome always comes back.
        Calling it again returns the same outcome."""
        if self._outcome is not None:
            return self._outcome
        if self._pending is not None:
            pending, self._pending = self._pending, None
            self._complete(pending, check=False)
        if self._result is not None:
            self._reconcile(self._result.get("modelUsage"))
        else:
            self._estimate()
        self._outcome = self._classify()
        return self._outcome

    def check_limits(self) -> None:
        """Inspect's token and cost limits on everything booked (``finish`` included);
        ``LimitExceededError`` when one is exceeded."""
        check_token_limit()
        check_cost_limit()

    def check_message_limit(self, before: int) -> None:
        """Inspect's message limit on ``before`` messages plus the main thread's so far."""
        check_message_limit(before + len(self._messages), raise_for_equal=False)

    @property
    def usage_basis(self) -> UsageBasis:
        """Where the booked output tokens come from: the ``result`` line's totals, an
        estimate (no result line), or the stream's placeholders alone (``finish`` not called,
        or a result line without ``modelUsage``)."""
        if self._estimated:
            return "estimated"
        result = self._result
        if result is not None and isinstance(result.get("modelUsage"), dict):
            return "result"
        return "stream"

    @property
    def stop_kind(self) -> OutcomeKind | None:
        """Set once the stream shows Claude Code must be stopped now: ``error`` (wrong
        model, or an API key instead of the subscription), ``auth_error`` or
        ``rate_limited`` (a rejected request: the run stops instead of retrying)."""
        if self._fatal is not None:
            return "error"
        if self._auth_failed:
            return "auth_error"
        if self._rate_limited or self._retried_429:
            return "rate_limited"
        return None

    @property
    def messages(self) -> list[ChatMessage]:
        """The main thread's conversation as Inspect messages (no system prompt, and no
        ``-p`` prompt: Claude Code does not echo it)."""
        return list(self._messages)

    @property
    def output(self) -> ModelOutput:
        """The main thread's last assistant message; else the result text."""
        for message in reversed(self._messages):
            if isinstance(message, ChatMessageAssistant):
                return ModelOutput(model=self._model_name, choices=[_choice(message)])
        text = self._result.get("result") if self._result else None
        return ModelOutput.from_content(self._model_name, text if isinstance(text, str) else "")

    @property
    def raw_lines(self) -> list[str]:
        """Stdout lines (without newlines), at most ``RAW_LINES_LIMIT`` bytes: the first and
        last halves, with a JSON marker line where the middle was dropped."""
        lines = list(self._head)
        if self._dropped:
            marker = {
                "type": "agenteval_truncated",
                "dropped_lines": self._dropped,
                "dropped_bytes": self._dropped_bytes,
            }
            lines.append(json.dumps(marker))
        lines.extend(line for line, _ in self._tail)
        return lines

    # ------------------------------------------------------------------ stream lines

    def _on_assistant(self, data: Mapping[str, object]) -> None:
        message = data.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        if not self._init_seen and model != SYNTHETIC_MODEL and self._fatal is None:
            self._fatal = "Claude Code called a model before its init line (login not checked)"
        error = data.get("error")
        if isinstance(error, str) and error:
            self._assistant_errors.append(error)
            if error == "authentication_failed":
                self._auth_failed = True
            elif error == "rate_limit":
                self._rate_limited = True
        if not isinstance(message, dict):
            return
        msg_id = message.get("id")
        if not isinstance(msg_id, str) or not msg_id:
            self._anonymous += 1
            msg_id = f"agenteval-anonymous-{self._anonymous}"
        thread = _thread(data)
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        usage = message.get("usage")
        pending = self._pending
        if pending is not None and pending.id == msg_id and pending.thread == thread:
            pending.blocks.extend(blocks)
            if isinstance(usage, dict):
                pending.usage = usage
            self._show(pending)
            return
        if msg_id in self._done:
            self._pending = None
            if pending is not None:
                self._complete(pending, check=True)
            self._late_fragment(thread, msg_id, blocks)
            return
        started = _Pending(
            id=msg_id,
            thread=thread,
            model=model if isinstance(model, str) and model else self._expected,
            input=self._inbox.pop(thread, []),
            blocks=blocks,
            usage=usage if isinstance(usage, dict) else {},
        )
        if thread is None:
            started.index = len(self._messages)
            self._messages.append(ChatMessageAssistant(content=""))
        self._pending = started
        self._show(started)
        if pending is not None:  # a new message: the open one is complete
            self._complete(pending, check=True)

    def _on_user(self, data: Mapping[str, object]) -> None:
        thread = _thread(data)
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        received: list[ChatMessage] = []
        if isinstance(content, str):
            received.append(ChatMessageUser(content=content))
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    call_id = str(block.get("tool_use_id") or "")
                    text = _result_text(block.get("content"))
                    received.append(
                        ChatMessageTool(
                            content=text,
                            tool_call_id=call_id or None,
                            function=self._tool_names.get(call_id),
                            error=ToolCallError("unknown", text) if block.get("is_error") else None,
                        )
                    )
                elif block.get("type") == "text":
                    received.append(ChatMessageUser(content=str(block.get("text") or "")))
        self._inbox.setdefault(thread, []).extend(received)
        if thread is None:
            self._messages.extend(received)

    def _on_system(self, data: Mapping[str, object]) -> None:
        subtype = data.get("subtype")
        if subtype == "init":
            self._init_seen = True
            self._set_session(data.get("session_id"))
            model = data.get("model")
            if not isinstance(model, str) or model_id(model) != self._expected:
                self._fatal = f"Claude Code started with model {model!r}, not {self._expected!r}"
            source = data.get("apiKeySource")
            if source not in SUBSCRIPTION_KEY_SOURCES:
                self._fatal = (
                    f"Claude Code reported apiKeySource {source!r}, not the subscription login"
                )
        elif subtype == "api_retry":
            status = data.get("error_status")
            error = data.get("error")
            if status == 429 or error == "rate_limit":
                self._retried_429 = True
            elif status == 401 or error == "authentication_failed":
                self._auth_failed = True

    def _on_rate_limit(self, data: Mapping[str, object]) -> None:
        info = data.get("rate_limit_info")
        if not isinstance(info, dict):
            return
        status = info.get("status")
        limit_type = info.get("rateLimitType")
        if status == "rejected":
            self._rate_limited = True
            resets_at = info.get("resetsAt")
            if isinstance(resets_at, int | float) and not isinstance(resets_at, bool):
                self._resets_at = int(resets_at)
            self._limit_type = limit_type if isinstance(limit_type, str) else None
        elif status == "allowed_warning":
            self._note(f"plan limit warning ({limit_type})")

    def _on_result(self, data: dict[str, object]) -> None:
        self._result = data
        self._set_session(data.get("session_id"))
        if data.get("is_error"):
            text = data.get("result")
            if isinstance(text, str):
                if _HIT_LIMIT.search(text):
                    self._rate_limited = True
                if _NOT_LOGGED_IN in text:
                    self._auth_failed = True

    # ------------------------------------------------------------------ booking

    def _show(self, pending: _Pending) -> None:
        """Refresh the main-thread message of ``pending`` (and the tool names)."""
        message = self._assistant(pending)
        if pending.index is not None:
            self._messages[pending.index] = message

    def _assistant(self, pending: _Pending) -> ChatMessageAssistant:
        content: list[Content] = []
        calls: list[ToolCall] = []
        for block in pending.blocks:
            kind = block.get("type")
            if kind == "text":
                content.append(ContentText(text=str(block.get("text") or "")))
            elif kind == "thinking":
                signature = block.get("signature")
                content.append(
                    ContentReasoning(
                        reasoning=str(block.get("thinking") or ""),
                        signature=signature if isinstance(signature, str) else None,
                    )
                )
            elif kind == "redacted_thinking":
                data = str(block.get("data") or "")
                content.append(ContentReasoning(reasoning=data, redacted=True))
            elif kind == "tool_use":
                call_id = str(block.get("id") or "")
                name = str(block.get("name") or "")
                arguments = block.get("input")
                self._tool_names[call_id] = name
                calls.append(
                    ToolCall(
                        id=call_id,
                        function=name,
                        arguments=arguments if isinstance(arguments, dict) else {},
                    )
                )
        text: str | list[Content] = content
        if not content:
            text = ""
        elif len(content) == 1 and isinstance(content[0], ContentText):
            text = content[0].text
        return ChatMessageAssistant(
            id=pending.id,
            content=text,
            tool_calls=calls or None,
            model=self._name_for(pending.model),
        )

    def _late_fragment(
        self, thread: str | None, msg_id: str, blocks: list[dict[str, object]]
    ) -> None:
        """A fragment of a message already booked (tool results can come back while the
        response still streams): add its blocks to the message and its event. Its usage
        is not booked again; the result line accounts for the true output tokens."""
        last = self._last_done.get(thread)
        if last is None or last[0].id != msg_id:
            self._note("an assistant fragment arrived long after its message was booked")
            return
        pending, event = last
        pending.blocks.extend(blocks)
        self._show(pending)
        if event is not None:
            choices = [_choice(self._assistant(pending))]
            event.output = event.output.model_copy(update={"choices": choices})
            transcript()._event_updated(event)

    def _complete(self, pending: _Pending, *, check: bool) -> None:
        self._done.add(pending.id)
        self._last_done[pending.thread] = (pending, None)
        message = self._assistant(pending)
        if pending.model == SYNTHETIC_MODEL:  # Claude Code's own text, no API call
            text = message.text
            if _HIT_LIMIT.search(text):
                self._rate_limited = True
            if _NOT_LOGGED_IN in text:
                self._auth_failed = True
            return
        name = self._name_for(pending.model)
        usage, cache_write_1h = _usage(pending.usage)
        output = ModelOutput(model=name, choices=[_choice(message)], usage=usage)
        metadata = {EVENT_SOURCE_METADATA: EVENT_SOURCE, "message_id": pending.id}
        event = self._event(name, pending.input, output, metadata)
        self._last_done[pending.thread] = (pending, event)
        self._completed.append((name, pending, usage.output_tokens))
        self._book(name, usage, cache_write_1h, check=check)

    def _reconcile(self, model_usage: object) -> None:
        if not isinstance(model_usage, dict):
            self._note("the result line has no modelUsage")
            return
        # per booked name: dated and undated keys of one model are one model
        targets: dict[str, tuple[_Tally, int | None]] = {}
        for key, raw in model_usage.items():
            if not isinstance(raw, dict) or key == SYNTHETIC_MODEL:
                continue
            name = self._name_for(str(key))
            summed, hour_total = targets.get(name, (_Tally(), None))
            summed.add(
                ModelUsage(
                    input_tokens=_int(raw.get("inputTokens")),
                    output_tokens=_int(raw.get("outputTokens")),
                    input_tokens_cache_read=_int(raw.get("cacheReadInputTokens")),
                    input_tokens_cache_write=_int(raw.get("cacheCreationInputTokens")),
                ),
                0,
            )
            if "cacheCreationEphemeral1hInputTokens" in raw:
                hour = _int(raw.get("cacheCreationEphemeral1hInputTokens"))
                hour_total = (hour_total or 0) + hour
            targets[name] = (summed, hour_total)
        for name, (target, hour_target) in targets.items():
            have = self._booked.get(name, _Tally())
            rest = _Tally(
                input=max(0, target.input - have.input),
                output=max(0, target.output - have.output),
                cache_read=max(0, target.cache_read - have.cache_read),
                cache_write=max(0, target.cache_write - have.cache_write),
            )
            fields = ("input", "output", "cache_read", "cache_write")
            over = [f for f in fields if getattr(have, f) > getattr(target, f)]
            if over:
                more = ", ".join(over)
                self._note(f"{name}: the stream showed more {more} tokens than modelUsage")
            if hour_target is not None:
                hour = hour_target - have.cache_write_1h
            elif have.cache_write:  # same share of 1-hour writes as the booked messages
                hour = rest.cache_write * have.cache_write_1h // have.cache_write
            else:
                hour = 0
            rest.cache_write_1h = min(rest.cache_write, max(0, hour))
            total = rest.input + rest.output + rest.cache_read + rest.cache_write
            if not total:
                continue
            usage = ModelUsage(
                input_tokens=rest.input,
                output_tokens=rest.output,
                total_tokens=total,
                input_tokens_cache_read=rest.cache_read,
                input_tokens_cache_write=rest.cache_write,
            )
            message = ChatMessageAssistant(
                content="[usage the stream's messages did not show; from the result line]",
                model=name,
            )
            output = ModelOutput(model=name, choices=[_choice(message)], usage=usage)
            metadata = {EVENT_SOURCE_METADATA: EVENT_SOURCE, RECONCILIATION_METADATA: True}
            self._event(name, [], output, metadata)
            self._book(name, usage, rest.cache_write_1h, check=False)

    def _estimate(self) -> None:
        """No result line: book each model's output tokens estimated from the content of its
        booked messages, beyond the placeholders already booked."""
        extra: dict[str, int] = {}
        for name, pending, booked in self._completed:
            chars = sum(len(json.dumps(block)) for block in pending.blocks)
            estimate = -(-chars // ESTIMATE_CHARS_PER_TOKEN)
            extra[name] = extra.get(name, 0) + max(0, estimate - booked)
        for name, output in extra.items():
            if not output:
                continue
            self._estimated = True
            usage = ModelUsage(output_tokens=output, total_tokens=output)
            message = ChatMessageAssistant(
                content="[output tokens estimated from content: Claude Code gave no result line]",
                model=name,
            )
            model_output = ModelOutput(model=name, choices=[_choice(message)], usage=usage)
            metadata = {EVENT_SOURCE_METADATA: EVENT_SOURCE, RECONCILIATION_METADATA: "estimated"}
            self._event(name, [], model_output, metadata)
            self._book(name, usage, 0, check=False)
        if self._completed:
            self._note("no result line: output tokens estimated from message content")

    def _event(
        self,
        name: str,
        input: Sequence[ChatMessage],
        output: ModelOutput,
        metadata: Mapping[str, object],
    ) -> ModelEvent:
        """Add a completed model event; its usage is booked after it, as Inspect does."""
        event = ModelEvent(
            model=name,
            role=self._role,
            input=list(input),
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
            output=output,
            completed=datetime.now(UTC),
            metadata=dict(metadata),
        )
        transcript()._event(event)
        return event

    def _book(self, name: str, usage: ModelUsage, cache_write_1h: int, *, check: bool) -> None:
        """Record ``usage`` (also the event's) as ``record_and_check_model_usage`` does."""
        cost = _cost(name, usage, cache_write_1h)
        if cost is not None:
            usage.total_cost = cost
        self._booked.setdefault(name, _Tally()).add(usage, cache_write_1h)

        set_model_usage(name, usage, sample_model_usage_context_var.get(None))
        set_model_usage(name, usage, model_usage_context_var.get(None))
        if self._role is not None:
            set_model_usage(self._role, usage, sample_role_usage_context_var.get(None))
            set_model_usage(self._role, usage, role_usage_context_var.get(None))
        record_model_usage(usage)
        set_active_sample_total_tokens(sample_total_tokens())
        set_active_sample_token_limit_usage(token_limit_usage())
        if check:
            check_token_limit()
        if cost is not None:
            record_model_cost(cost)
            set_active_sample_total_cost(sample_total_cost())
            if check:
                check_cost_limit()

    # ------------------------------------------------------------------ helpers

    def _classify(self) -> StreamOutcome:
        result = self._result
        is_error = bool(result.get("is_error")) if result else False
        subtype = result.get("subtype") if result else None
        if result is not None and subtype != "success":
            is_error = True
        kind: OutcomeKind
        if self._fatal is not None:
            kind = "error"
        elif self._auth_failed:
            kind = "auth_error"
        elif self._rate_limited or (self._retried_429 and (result is None or is_error)):
            kind = "rate_limited"
        elif result is None:
            kind = "no_result"
        elif is_error and (
            result.get("terminal_reason") == "api_error"
            or result.get("api_error_status") is not None
            or self._assistant_errors
        ):
            kind = "api_error"
        elif is_error:
            kind = "error"
        else:
            kind = "ok"
        return StreamOutcome(
            kind=kind,
            is_error=kind != "ok",
            resets_at=self._resets_at,
            limit_type=self._limit_type,
            session_id=self._session_id,
            result=result,
            message=self._message(kind),
        )

    def _message(self, kind: OutcomeKind) -> str:
        parts = [f"Claude Code run: {kind}"]
        if self._fatal is not None:
            parts.append(self._fatal)
        result = self._result
        if result is not None:
            for key in ("subtype", "terminal_reason", "api_error_status", "num_turns"):
                value = result.get(key)
                if value is not None:
                    parts.append(f"{key} {value}")
        elif kind != "no_result":
            parts.append("no result line")
        if self._limit_type or self._resets_at is not None:
            parts.append(f"plan limit {self._limit_type or '?'} resets at {self._resets_at}")
        if self._assistant_errors:
            parts.append(f"API errors {', '.join(sorted(set(self._assistant_errors)))}")
        text = result.get("result") if result else None
        if kind != "ok" and isinstance(text, str) and text:
            parts.append(repr(text[:_MESSAGE_TEXT]))
        return _TOKEN.sub("sk-ant-[redacted]", "; ".join(parts))

    def _name_for(self, raw_id: str) -> str:
        normalized = model_id(raw_id)
        if not normalized or normalized == self._expected:
            return self._model_name
        return f"{self._provider}/{normalized}"

    def _set_session(self, value: object) -> None:
        if isinstance(value, str) and value:
            self._session_id = value

    def _note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    def _keep_raw(self, line: str) -> None:
        line = line.rstrip("\r\n")
        size = len(line.encode("utf-8", "replace")) + 1
        half = RAW_LINES_LIMIT // 2
        if not self._tail and self._head_bytes + size <= half:
            self._head.append(line)
            self._head_bytes += size
            return
        self._tail.append((line, size))
        self._tail_bytes += size
        while self._tail_bytes > half and self._tail:
            _, dropped = self._tail.popleft()
            self._tail_bytes -= dropped
            self._dropped += 1
            self._dropped_bytes += dropped


def model_id(raw: str) -> str:
    """A Claude model id without its snapshot date or ``[...]`` context suffix."""
    return _SNAPSHOT.sub("", _CONTEXT.sub("", raw.strip()))


def _thread(data: Mapping[str, object]) -> str | None:
    parent = data.get("parent_tool_use_id")
    return parent if isinstance(parent, str) and parent else None


def _choice(message: ChatMessageAssistant) -> ChatCompletionChoice:
    return ChatCompletionChoice(
        message=message, stop_reason="tool_calls" if message.tool_calls else "stop"
    )


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(0, int(value))


def _usage(raw: Mapping[str, object]) -> tuple[ModelUsage, int]:
    """A message's ``usage`` as Inspect usage, and its 1-hour cache writes."""
    input_tokens = _int(raw.get("input_tokens"))
    output_tokens = _int(raw.get("output_tokens"))
    cache_read = _int(raw.get("cache_read_input_tokens"))
    cache_write = _int(raw.get("cache_creation_input_tokens"))
    split = raw.get("cache_creation")
    hour = _int(split.get("ephemeral_1h_input_tokens")) if isinstance(split, dict) else 0
    usage = ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens + cache_read + cache_write,
        input_tokens_cache_read=cache_read,
        input_tokens_cache_write=cache_write,
    )
    return usage, min(hour, cache_write)


def _cost(name: str, usage: ModelUsage, cache_write_1h: int) -> float | None:
    """Cost at the prices registered for ``name`` (``set_model_info``), 1-hour cache
    writes at Inspect's 1-hour rate; ``None`` when ``name`` has no price."""
    info = _get_model_info_direct(name)
    if info is None or info.cost is None:
        return None
    five_minute = (usage.input_tokens_cache_write or 0) - cache_write_1h
    cost = compute_model_cost(
        info.cost, usage.model_copy(update={"input_tokens_cache_write": five_minute})
    )
    if cache_write_1h:
        cost += compute_model_cost(
            info.cost, ModelUsage(input_tokens_cache_write=cache_write_1h), cache_ttl="1h"
        )
    return cost


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                elif block.get("type") == "image":
                    parts.append("[image]")
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else str(content)
