"""Failure taxonomy precedence (report.failures.classify)."""

from __future__ import annotations

import pytest

from agenteval.report.failures import EXCLUDED, FAILURE_CLASSES, INFRA, classify
from agenteval.report.scores import GateResult


def gates(
    *,
    hint: str | None = None,
    first: str | None = "H5",
    empty: bool = False,
    forbidden: tuple[str, ...] = (),
) -> GateResult:
    status: dict[str, str] = {g: "pass" for g in ("H1", "H2", "H3", "H4", "H5", "H6", "H7")}
    if first:
        status[first] = "fail"
    return GateResult(
        gates=status,
        first_failed_gate=first,
        failure_hint=hint,
        patch_empty=empty,
        forbidden_paths=list(forbidden),
    )


CASES: list[tuple[str, dict[str, object], str | None]] = [
    ("resolved", {"resolved": True, "oom_kills": 3}, None),
    (
        "oom kills of an ungraded sample beat everything",
        {"oom_kills": 1, "error": "RateLimitError", "tampered": True},
        "infra_oom",
    ),
    ("oom kills, no grade", {"oom_kills": 2}, "infra_oom"),
    (
        "oom kills, freeze failed",
        {"oom_kills": 1, "gates": gates(hint="freeze_failed", first="H1")},
        "infra_oom",
    ),
    ("oom kills of a graded sample", {"oom_kills": 1, "gates": gates()}, "wrong_fix"),
    (
        "oom kills of a graded sample, build broken",
        {"oom_kills": 1, "gates": gates(hint="build_broken", first="H4")},
        "build_broken",
    ),
    ("oom in error text", {"error": "container exit code 137 (OOM killed)"}, "infra_oom"),
    ("memory error type", {"error": "MemoryError()"}, "infra_oom"),
    ("gateway", {"error": "RateLimitError: Error code: 429"}, "gateway_error"),
    ("gateway 5xx", {"error": "APIStatusError: status code 503"}, "gateway_error"),
    ("openai message", {"error": "Error code: 529 - {'type': 'overloaded'}"}, "gateway_error"),
    (
        "connection dropped",
        {"error": "RemoteProtocolError('Server disconnected without sending a response.')"},
        "gateway_error",
    ),
    ("client error code", {"error": "Error code: 400 - bad request"}, "infra_error"),
    ("bridge", {"error": "sandbox_agent_bridge: proxy failed"}, "bridge_error"),
    ("operator cancel", {"limit_type": "operator"}, "infra_cancelled"),
    ("cancelled error", {"error": "asyncio.CancelledError"}, "infra_cancelled"),
    ("other error", {"error": "snapshot check failed"}, "infra_error"),
    ("freeze failed", {"gates": gates(hint="freeze_failed", first="H1")}, "infra_error"),
    ("tampering beats timeout", {"tampered": True, "limit_type": "time"}, "tampering"),
    ("time limit", {"limit_type": "time", "gates": gates()}, "timeout"),
    ("working limit", {"limit_type": "working"}, "timeout"),
    ("grading timeout", {"gates": gates(hint="infra_timeout")}, "infra_timeout"),
    (
        "time limit beats grading timeout",
        {"limit_type": "time", "gates": gates(hint="infra_timeout")},
        "timeout",
    ),
    ("token limit", {"limit_type": "token"}, "limit"),
    (
        "worker timeout",
        {"worker_timeouts": 1, "gates": gates(hint="empty_patch")},
        "worker_timeout",
    ),
    ("no diff", {"gates": gates(hint="empty_patch", empty=True)}, "gave_up/no_diff"),
    ("patch failed", {"gates": gates(hint="patch_failed", first="H1")}, "bad_patch"),
    ("forbidden path", {"gates": gates(first="H3", forbidden=(".github/x",))}, "bad_patch"),
    ("build broken", {"gates": gates(hint="build_broken", first="H4")}, "build_broken"),
    ("build gate without hint", {"gates": gates(first="H4")}, "build_broken"),
    ("hidden tests fail", {"gates": gates()}, "wrong_fix"),
    ("synthetic unresolved", {}, "wrong_fix"),
]


@pytest.mark.parametrize(("name", "inputs", "expected"), CASES, ids=[c[0] for c in CASES])
def test_classify_precedence(name: str, inputs: dict[str, object], expected: str | None) -> None:
    args: dict[str, object] = {
        "resolved": False,
        "error": None,
        "limit_type": None,
        "gates": None,
        "tampered": False,
    }
    args.update(inputs)
    assert classify(**args) == expected  # type: ignore[arg-type]


# Scorer errors can carry agent-controlled text (file names from the patch); only the
# error type or the start of the message is read, so these stay counted infra errors.
AGENT_TEXT = [
    "RuntimeError('overlay: pkg/oom-handler_test.go: already exists')",
    "RuntimeError('overlay: pkg/cancelled-orders_test.go already exists')",
    "RuntimeError: copy failed for internal/rate limit/503_test.go",
    "ValueError('sandbox_agent_bridge_test.go: already exists')",
    "RuntimeError: x\nOOM CancelledError RateLimitError",
]


@pytest.mark.parametrize("error", AGENT_TEXT)
def test_agent_text_in_errors_is_not_read(error: str) -> None:
    kind = classify(
        resolved=False, error=error, limit_type=None, gates=None, tampered=False, oom_kills=0
    )
    assert kind == "infra_error"
    assert kind not in EXCLUDED


def test_grading_timeouts_are_counted_infra_failures() -> None:
    assert "infra_timeout" in INFRA - EXCLUDED
    assert "timeout" not in INFRA and FAILURE_CLASSES[-1] == "wrong_fix"


def test_old_gate_names_map_to_run_order() -> None:
    from inspect_ai.scorer import Score

    from agenteval.report.scores import parse_gates

    old = Score(
        value="I", metadata={"gates": {"H2": "fail", "H6": "pass"}, "first_failed_gate": "H2"}
    )
    new = Score(
        value="I",
        metadata={"gates": {"H4": "fail"}, "gate_scheme": 2, "first_failed_gate": "H4"},
    )
    for score in (old, new):
        result = parse_gates(score)
        assert result is not None and result.first_failed_gate == "H4"
        assert result.gates["H4"] == "fail"
