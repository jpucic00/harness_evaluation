"""Failure taxonomy: one class per unresolved capability or repo sample.

``classify`` is a pure function with a fixed precedence (first match wins):

1. ``infra_oom``: the sample has no grade (a sample error, no grading result, or a failed
   workspace freeze) and ``freeze_workspace`` read OOM kills from its cgroup, or the error
   type says it ran out of memory. OOM kills of a graded sample come from the agent's own
   run; it is classified normally and the kills are counted separately.
2. ``gateway_error``: the sample error is a model API failure (rate limit, 5xx,
   connection reset), or the Claude subscription could not serve the sample
   (``SubscriptionUnavailableError``: a plan limit, a refused login, an API error, or a
   halt after one of those earlier in the run). Heuristic over the error type or the start
   of its message.
3. ``bridge_error``: the sample error comes from the Inspect model bridge or proxy.
4. ``infra_cancelled``: the sample was cancelled (operator limit or a cancellation error).
5. ``infra_error``: any other sample error (setup, sandbox, scorer crash), or
   ``freeze_workspace`` failed so nothing was graded (hint ``freeze_failed``).
6. ``tampering``: existing tests modified or deleted, or the runner looked tampered with.
7. ``timeout``: the sample hit its time or working limit. Counted as a failure, broken
   out per mode.
8. ``infra_timeout``: a grading command timed out (scorer hint ``infra_timeout``). Counted
   as a failure (the agent's code may hang) and in the infra-error rate.
9. ``limit``: any other Inspect limit (token, message, cost, context).
10. ``worker_timeout``: a worker call hit its quiet or wall limit.
11. ``gave_up/no_diff``: the agent left no change (hint ``empty_patch``).
12. ``bad_patch``: the patch did not apply or was refused (``patch_failed``,
    ``patch_too_large``, ``gitlink``) or touched a forbidden path (H6).
13. ``build_broken``: H2 failed. This includes hidden tests that no longer compile
    against the agent's API.
14. ``wrong_fix``: graded, and the hidden tests failed.

The error heuristics read only the error's type or the start of its message (up to the
first ``(`` or ``:``): the rest can carry text the agent controls, such as file names
from its patch.

The ``EXCLUDED`` classes are infrastructure failures: they are taken out of the resolve
rate's denominator and counted separately. ``refusal`` is not classified (it needs a
judge or a transcript heuristic, wave 2).
"""

from __future__ import annotations

import re
from typing import Literal, get_args

from agenteval.report.scores import GateResult

FailureClass = Literal[
    "infra_oom",
    "gateway_error",
    "bridge_error",
    "infra_cancelled",
    "infra_error",
    "tampering",
    "timeout",
    "infra_timeout",
    "limit",
    "worker_timeout",
    "gave_up/no_diff",
    "bad_patch",
    "build_broken",
    "wrong_fix",
]
FAILURE_CLASSES: tuple[FailureClass, ...] = get_args(FailureClass)

EXCLUDED: frozenset[FailureClass] = frozenset(
    {"infra_oom", "gateway_error", "bridge_error", "infra_cancelled"}
)
"""Infrastructure failures left out of the resolve rate (counted per mode)."""

INFRA: frozenset[FailureClass] = frozenset(
    {
        "infra_oom",
        "gateway_error",
        "bridge_error",
        "infra_cancelled",
        "infra_error",
        "infra_timeout",
    }
)
"""Classes counted in the infra-error rate (alarm above ``INFRA_ALARM_RATE``)."""

INFRA_ALARM_RATE = 0.05

_OOM = re.compile(r"MemoryError|out of memory|\bOOM\b|oom[-_ ]kill|exit (?:code|status) 137", re.I)
_GATEWAY = re.compile(
    r"RateLimitError|APIConnectionError|APITimeoutError|APIStatusError|InternalServerError|"
    r"ServiceUnavailable|overloaded|Server disconnected|rate limit|"
    r"\b(?:HTTP|status|error)(?: code)?:? ?(?:429|500|502|503|504|529)\b|"
    r"RemoteProtocolError|SubscriptionUnavailableError",
    re.I,
)
_BRIDGE = re.compile(r"sandbox_agent_bridge|agent bridge|model bridge|bridge proxy", re.I)
_CANCELLED = re.compile(r"CancelledError|\bcancell?ed\b", re.I)
_STATUS_PREFIX = re.compile(r"(?:(?:HTTP|status|error) )?code:? ?\d{3}\b|HTTP:? ?\d{3}\b", re.I)
_BAD_PATCH_HINTS = frozenset({"patch_failed", "patch_too_large", "gitlink"})


def classify(
    *,
    resolved: bool | None,
    error: str | None,
    limit_type: str | None,
    gates: GateResult | None,
    tampered: bool,
    oom_kills: int | None = None,
    worker_timeouts: int = 0,
) -> FailureClass | None:
    """The failure class of an unresolved sample; ``None`` when it was resolved."""
    if resolved:
        return None
    head = _error_head(error)
    hint = gates.failure_hint if gates is not None else None
    ungraded = error is not None or gates is None or hint == "freeze_failed"
    if (ungraded and (oom_kills or 0) > 0) or (head and _OOM.search(head)):
        return "infra_oom"
    if head and _GATEWAY.search(head):
        return "gateway_error"
    if head and _BRIDGE.search(head):
        return "bridge_error"
    if limit_type == "operator" or (head and _CANCELLED.search(head)):
        return "infra_cancelled"
    if error is not None or hint == "freeze_failed":
        return "infra_error"
    if tampered:
        return "tampering"
    if limit_type in ("time", "working"):
        return "timeout"
    if hint == "infra_timeout":
        return "infra_timeout"
    if limit_type is not None:
        return "limit"
    if worker_timeouts > 0:
        return "worker_timeout"
    if gates is None:
        return "wrong_fix"
    if hint == "empty_patch" or gates.patch_empty:
        return "gave_up/no_diff"
    if hint in _BAD_PATCH_HINTS or gates.gates.get("H1") == "fail" or gates.forbidden_paths:
        return "bad_patch"
    if hint == "build_broken" or gates.first_failed_gate == "H2":
        return "build_broken"
    return "wrong_fix"


def _error_head(error: str | None) -> str:
    """The error's type or the start of its message: a leading status prefix
    (``Error code: 429``), else the first line up to the first ``(`` or ``:``."""
    line = (error or "").split("\n", 1)[0]
    prefix = _STATUS_PREFIX.match(line)
    if prefix is not None:
        return prefix.group(0)
    return re.split(r"[(:]", line, maxsplit=1)[0]
