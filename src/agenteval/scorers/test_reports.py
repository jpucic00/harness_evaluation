"""Test-report parsing for repo grading: JUnit XML (surefire, pytest ``--junitxml``),
``go test -json`` streams and Maven's console output (``parse_maven_console``, for the
runner-integrity cross-check), plus the selector matching that turns parsed results into
fail-to-pass / pass-to-pass verdicts.

Pure functions of the report data: the grader (``repo_grade.py``) reads the reports in
the guest and passes their bytes here.

- Test ids are ``<container>::<name>``: ``classname::name`` for JUnit (parameterised
  names such as ``name[1]`` kept as-is), ``Package::Test/sub`` for Go.
- An id seen more than once (reruns, several report files, several commands) keeps its
  worst outcome: ERROR > FAILED > SKIPPED > PASSED (``merge_results``).
- A selector that matches nothing is NONE, which fails like FAILED.
"""

from __future__ import annotations

import fnmatch
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal

Outcome = Literal["PASSED", "FAILED", "ERROR", "SKIPPED"]
SelectorStatus = Literal["PASSED", "FAILED", "NONE"]

MAX_REPORT_BYTES = 8 * 1024 * 1024
"""Per report file; a larger file is rejected, not truncated."""
_SEVERITY: dict[str, int] = {"PASSED": 0, "SKIPPED": 1, "FAILED": 2, "ERROR": 3}
_GO_OUTCOMES: dict[str, Outcome] = {"pass": "PASSED", "fail": "FAILED", "skip": "SKIPPED"}
_GLOB_CHARS = frozenset("*?[")
MODULE_PREFIX = "module:"


class ReportError(ValueError):
    """A report that is not read: DTD or entity declarations, over the size cap, not
    UTF-8 compatible, or malformed (for example truncated)."""


@dataclass(frozen=True)
class TestResult:
    __test__: ClassVar[bool] = False  # not a pytest test class

    id: str
    outcome: Outcome
    source: str
    """Report path relative to the grading copy (JUnit), or the command (Go)."""
    flaky: bool = False
    """Surefire reran the test and a rerun passed (``flakyFailure``/``flakyError``)."""

    @property
    def container(self) -> str:
        return self.id.partition("::")[0]

    @property
    def name(self) -> str:
        return self.id.partition("::")[2]


TestResults = dict[str, TestResult]


def add_result(results: TestResults, result: TestResult) -> None:
    """Add ``result``, keeping the worse outcome when its id is already present."""
    old = results.get(result.id)
    if old is None or _SEVERITY[result.outcome] > _SEVERITY[old.outcome]:
        results[result.id] = result


def merge_results(parts: Iterable[TestResults]) -> TestResults:
    merged: TestResults = {}
    for part in parts:
        for result in part.values():
            add_result(merged, result)
    return merged


# --------------------------------------------------------------------------- JUnit XML


def parse_junit_xml(data: bytes, source: str) -> TestResults:
    """Every ``<testcase>`` in a JUnit XML report (``<testsuites>`` or ``<testsuite>``
    root). ``failure`` gives FAILED, ``error`` ERROR, ``skipped`` SKIPPED; surefire's
    ``flakyFailure``/``flakyError`` without a final failure is PASSED and flagged, and
    ``rerunFailure``/``rerunError`` alone is FAILED. Raises ReportError."""
    if len(data) > MAX_REPORT_BYTES:
        raise ReportError(f"{source}: over {MAX_REPORT_BYTES} bytes")
    if b"\0" in data:
        raise ReportError(f"{source}: not UTF-8 or ASCII compatible")
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ReportError(f"{source}: DTD or entity declarations are not allowed")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as ex:
        raise ReportError(f"{source}: {ex}") from ex
    results: TestResults = {}
    for case in root.iter("testcase"):
        name = case.get("name") or ""
        tags = {child.tag for child in case}
        if "error" in tags:
            outcome: Outcome = "ERROR"
        elif "failure" in tags or tags & {"rerunFailure", "rerunError"}:
            outcome = "FAILED"
        elif "skipped" in tags:
            outcome = "SKIPPED"
        else:
            outcome = "PASSED"
        flaky = outcome == "PASSED" and bool(tags & {"flakyFailure", "flakyError"})
        add_result(
            results, TestResult(f"{case.get('classname') or ''}::{name}", outcome, source, flaky)
        )
    return results


# --------------------------------------------------------------------------- go test -json


@dataclass(frozen=True)
class GoParse:
    results: TestResults
    build_broken: frozenset[str]
    """Packages whose test binary did not build (or set up)."""
    non_json_lines: int
    failed_packages: frozenset[str] = frozenset()
    """Packages with a package-level ``fail``: a failed test, a failed build, or a failure
    outside any test (an ``init`` panic, ``TestMain`` calling ``os.Exit(1)``)."""


def parse_go_test_json(stream: str, source: str = "go test -json") -> GoParse:
    """Test outcomes from ``go test -json`` output. A package-level ``fail`` while some
    of its tests have started but not finished (a panic, ``os.Exit``) marks those tests
    FAILED; tests that never started stay absent. Lines that are not JSON objects
    (compiler output on older Go versions, a truncated last line) are counted."""
    results: TestResults = {}
    running: dict[str, set[str]] = {}
    broken: set[str] = set()
    failed: set[str] = set()
    bad = 0
    for line in stream.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(event, dict):
            bad += 1
            continue
        action, package, test = event.get("Action"), event.get("Package"), event.get("Test")
        if not isinstance(action, str) or not isinstance(package, str):
            continue  # build-output/build-fail events carry ImportPath instead
        if isinstance(test, str) and test:
            if action == "run":
                running.setdefault(package, set()).add(test)
            elif action in _GO_OUTCOMES:
                running.get(package, set()).discard(test)
                add_result(results, TestResult(f"{package}::{test}", _GO_OUTCOMES[action], source))
            continue
        if action == "output":
            output = event.get("Output")
            if isinstance(output, str) and (
                "[build failed]" in output or "[setup failed]" in output
            ):
                broken.add(package)
        elif action == "fail":
            failed.add(package)
            if event.get("FailedBuild"):
                broken.add(package)
            for name in sorted(running.pop(package, set())):
                add_result(results, TestResult(f"{package}::{name}", "FAILED", source))
        elif action in ("pass", "skip"):
            running.pop(package, None)
    return GoParse(results, frozenset(broken), bad, frozenset(failed))


# --------------------------------------------------------------------------- Maven console

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MAVEN_CLASS_LINE = re.compile(
    r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)"
    r"(?:, Flakes: \d+)?, Time elapsed: [^\n]*? -{1,2} in ([\w.$]+)"
)
_MAVEN_TEST_GOAL = re.compile(
    r"\[ERROR\] Failed to execute goal org\.apache\.maven\.plugins:"
    r"maven-(?:surefire|failsafe)-plugin:\S+ \([^)]*\) on project \S+: There are test failures"
)


@dataclass(frozen=True)
class MavenConsole:
    """Facts from Maven's console output that can only add runner-integrity evidence:
    test output is echoed into the console, so lines can be added but not removed."""

    class_failures: Mapping[str, int]
    """Outer class (name before the first "$") -> max(failures + errors) over its
    "Tests run: ... -- in <class>" lines; echoed fake lines cannot lower it."""
    test_failures: bool
    """A "Failed to execute goal org.apache.maven.plugins:maven-(surefire|failsafe)-plugin:...
    on project ...: There are test failures" line."""
    class_passed: Mapping[str, int] = field(default_factory=dict)
    """Outer class -> the most tests that can have passed in it: the sum over its class
    names of the smallest run - failures - errors - skipped of that name's lines; echoed
    fake lines cannot raise it."""


def parse_maven_console(text: str) -> MavenConsole:
    """Per-class counts and the surefire/failsafe "There are test failures" goal line
    (ANSI colours and carriage returns stripped). Both are matched anywhere in a line, and
    every "Tests run: " is tried on its own, so output a test prints without a newline
    in front of Maven's line hides nothing. No trailer or BUILD-line logic: the agent can
    append lines after the real trailer."""
    text = _ANSI.sub("", text).replace("\r", "")
    failures: dict[str, int] = {}
    passed: dict[str, int] = {}
    for start in re.finditer("Tests run: ", text):
        match = _MAVEN_CLASS_LINE.match(text, start.start())
        if match is None:
            continue
        run, failed, errors, skipped = (int(match.group(i)) for i in range(1, 5))
        name = match.group(5)
        outer = name.split("$")[0]
        failures[outer] = max(failures.get(outer, 0), failed + errors)
        allowed = max(run - failed - errors - skipped, 0)
        passed[name] = min(passed.get(name, allowed), allowed)
    by_outer: dict[str, int] = {}
    for name, allowed in passed.items():
        outer = name.split("$")[0]
        by_outer[outer] = by_outer.get(outer, 0) + allowed
    return MavenConsole(failures, bool(_MAVEN_TEST_GOAL.search(text)), by_outer)


# --------------------------------------------------------------------------- selectors


@dataclass(frozen=True)
class SelectorMatch:
    selector: str
    status: SelectorStatus
    ids: tuple[str, ...]
    """Matched test ids."""
    expected_count: int | None = None


@dataclass(frozen=True)
class SelectorOutcome:
    matches: tuple[SelectorMatch, ...]

    def _with(self, status: SelectorStatus) -> list[str]:
        return [m.selector for m in self.matches if m.status == status]

    @property
    def passed(self) -> list[str]:
        return self._with("PASSED")

    @property
    def failed(self) -> list[str]:
        return self._with("FAILED")

    @property
    def missing(self) -> list[str]:
        return self._with("NONE")

    @property
    def all_passed(self) -> bool:
        return all(m.status == "PASSED" for m in self.matches)


def _in_module(result: TestResult, path: str) -> bool:
    path = path.strip("/")
    container = result.container
    return (
        result.source.startswith(f"{path}/")
        or container == path
        or container.startswith(f"{path}/")
    )


def _group_status(found: list[TestResult], expected: int | None) -> SelectorStatus:
    if not found or len(found) < (expected or 1):
        return "NONE"
    if any(r.outcome in ("FAILED", "ERROR") for r in found):
        return "FAILED"
    return "PASSED" if any(r.outcome == "PASSED" for r in found) else "FAILED"


def match_selectors(
    selectors: Iterable[str],
    results: TestResults,
    expected_counts: Mapping[str, int] | None = None,
) -> SelectorOutcome:
    """One verdict per selector:

    - an exact id passes when that test PASSED (SKIPPED counts as not passed);
    - ``container::<glob>`` (fnmatch on the name, ``container::*`` for all) and
      ``module:<path>`` (tests whose report lies under the repo-relative ``<path>/``, or
      whose container is ``<path>`` or below it: a Go package given by its full import
      path, and its sub-packages) pass when
      at least one matched test PASSED and none FAILED or errored; skipped tests are
      ignored. They need at least one match, or at least ``expected_counts[selector]``
      (from ``admission.json``), else they are NONE.
    """
    counts = expected_counts or {}
    out: list[SelectorMatch] = []
    for selector in selectors:
        expected = counts.get(selector)
        if selector in results:
            result = results[selector]
            status: SelectorStatus = "PASSED" if result.outcome == "PASSED" else "FAILED"
            out.append(SelectorMatch(selector, status, (selector,), expected))
            continue
        if selector.startswith(MODULE_PREFIX) and "::" not in selector:
            path = selector.removeprefix(MODULE_PREFIX)
            found = [r for r in results.values() if path and _in_module(r, path)]
        elif "::" in selector and _GLOB_CHARS & set(selector.partition("::")[2]):
            container, _, pattern = selector.partition("::")
            found = [
                r
                for r in results.values()
                if r.container == container and fnmatch.fnmatchcase(r.name, pattern)
            ]
        else:
            found = []
        ids = tuple(sorted(r.id for r in found))
        out.append(SelectorMatch(selector, _group_status(found, expected), ids, expected))
    return SelectorOutcome(tuple(out))
