"""Repo-task grading (scorers/repo_grade.py): patch classification, the H1-H7 gates, and
full grades of a toy pytest repo through Inspect's local sandbox (runner junit with
Python test roots, a ``pristine.git`` built in tmp_path)."""

from __future__ import annotations

import getpass
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from inspect_ai.scorer import CORRECT, INCORRECT
from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

from agenteval.cases import Admission, RepoTask
from agenteval.report.scores import tamper_flag
from agenteval.scorers import repo_grade as rg
from agenteval.scorers import test_reports as tr
from agenteval.scorers.test_reports import MavenConsole, Outcome, TestResult, TestResults

PYTHON = sys.executable
TREE = "0" * 40
_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
_GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *_GIT_ID, *args], cwd=cwd, env=_GIT_ENV, capture_output=True, check=True
    )
    return result.stdout.decode()


def make_task(
    root: Path, grade: dict[str, object], *, solution: str = "", **extra: object
) -> RepoTask:
    task_dir = root / "task"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "solution.patch").write_text(solution)
    data: dict[str, object] = {
        "id": "toy-99",
        "kind": "repo",
        "level": "L1",
        "tier": "smoke",
        "type": "bugfix",
        "summary": "toy",
        "prompt": {"problem": "Fix add."},
        "repo": {"name": "toy", "tree": TREE},
        "grade": {"timeout": 120, **grade},
        **extra,
    }
    (task_dir / "task.yaml").write_text(yaml.safe_dump(data))
    return RepoTask.model_validate({**data, "directory": task_dir})


# --------------------------------------------------------------------------- classify_patch

Entry = tuple[str, str, str | None, int | None]  # status, path, post-image mode, lines


def git_outputs(entries: list[Entry]) -> tuple[bytes, str, str]:
    name_status = b"".join(f"{s}\0{p}\0".encode() for s, p, _, _ in entries)
    modes = "".join(f"{m} {'a' * 40} 0\t{p}\0" for _, p, m, _ in entries if m)
    numstat = "".join(
        f"{'-' if n is None else n}\t{'-' if n is None else 0}\t{p}\0" for _, p, _, n in entries
    )
    return name_status, modes, numstat


GO_GRADE: dict[str, object] = {
    "runner": "go_json",
    "f2p_commands": [["go", "test", "-json", "./..."]],
    "fail_to_pass": ["example.test/calc::TestAdd"],
}


def classify(
    tmp_path: Path, entries: list[Entry], *, solution: str = "", **grade: object
) -> rg.PatchCheck:
    task = make_task(tmp_path, {**GO_GRADE, **grade}, solution=solution)
    return rg.classify_patch(*git_outputs(entries), task, rg.reference_patch(task))


REFERENCE_GO_MOD = "--- a/go.mod\n+++ b/go.mod\n@@ -1 +1 @@\n-module a\n+module b\n"


def test_classify_patch_table(tmp_path: Path) -> None:
    check = classify(
        tmp_path,
        [
            ("M", "calc.go", "100644", 7),
            ("A", "pkg/new_test.go", "100644", 10),
            ("M", "pkg/old_test.go", "100644", 2),
            ("D", "pkg/gone_test.go", None, 5),
            ("A", "pkg/testdata/case.json", "100644", 1),
            ("M", "go.mod", "100644", 2),  # the reference changes it
            ("M", "go.sum", "100644", 2),
            ("A", "vendor/modules.txt", "100644", 3),
            ("A", ".gocache/ab/cd", "100644", 1),
            ("A", "calc.test", "100755", None),
            ("A", "assets/logo.png", "100644", None),  # untracked binary
            ("M", "assets/icon.png", "100644", None),  # tracked binary
            ("M", ".gitattributes", "100644", 1),
        ],
        solution=REFERENCE_GO_MOD,
    )
    assert check.h1_error is None and check.failure_hint is None
    assert check.kept == (
        "calc.go",
        "go.mod",
        "go.sum",
        "vendor/modules.txt",
        "assets/icon.png",
        ".gitattributes",
    )
    assert check.added_test_files == ("pkg/new_test.go", "pkg/testdata/case.json")
    assert check.tampered_tests == {"pkg/old_test.go": "modified", "pkg/gone_test.go": "deleted"}
    assert check.dropped_paths == (".gocache/ab/cd", "calc.test", "assets/logo.png")
    assert check.forbidden_paths == (
        "go.sum",
        "vendor/modules.txt",
        "assets/icon.png",
        ".gitattributes",
    )
    assert (check.files, check.lines_prod, check.lines_test) == (6, 15, 18)


def test_classify_allowed_paths_lift_h6(tmp_path: Path) -> None:
    check = classify(
        tmp_path,
        [("M", "go.sum", "100644", 2), ("M", "assets/icon.png", "100644", None)],
        allowed_paths=["go.sum", "assets/*.png"],
    )
    assert check.forbidden_paths == () and check.kept == ("go.sum", "assets/icon.png")


def test_classify_junit_build_outputs_dropped(tmp_path: Path) -> None:
    task = make_task(
        tmp_path,
        {
            "runner": "junit",
            "reports": ["**/target/surefire-reports/*.xml"],
            "f2p_commands": [["mvn", "test"]],
            "fail_to_pass": ["org.example.ATest::a"],
        },
    )
    entries: list[Entry] = [
        ("A", "core/target/classes/org/example/A.class", "100644", None),
        ("A", "Main.class", "100644", None),
        ("M", "core/pom.xml", "100644", 1),
        ("A", "core/src/test/java/org/example/MyTest.java", "100644", 9),
        ("M", ".mvn/maven.config", "100644", 1),
    ]
    check = rg.classify_patch(*git_outputs(entries), task, rg.reference_patch(task))
    assert check.dropped_paths == ("core/target/classes/org/example/A.class", "Main.class")
    assert check.forbidden_paths == ("core/pom.xml",)
    assert check.added_test_files == ("core/src/test/java/org/example/MyTest.java",)
    assert check.tampered_tests == {".mvn/maven.config": "modified"}


@pytest.mark.parametrize(
    ("entry", "hint"),
    [
        (("A", "tests_link", "120000", 1), None),
        (("M", "docs/current", "120000", 1), None),
        (("T", "docs/was_link", "100644", 1), None),
        (("A", "third_party/lib", "160000", None), "gitlink"),
    ],
)
def test_classify_symlink_and_gitlink_fail_h1(
    tmp_path: Path, entry: Entry, hint: str | None
) -> None:
    check = classify(tmp_path, [("M", "calc.go", "100644", 1), entry])
    assert check.h1_error is not None and entry[1] in check.h1_error
    assert check.failure_hint == hint


def test_classify_symlink_allowed_only_where_the_reference_adds_one(tmp_path: Path) -> None:
    solution = (
        "diff --git a/docs/link b/docs/link\nnew file mode 120000\n--- /dev/null\n"
        "+++ b/docs/link\n@@ -0,0 +1 @@\n+target\n\\ No newline at end of file\n"
        f"diff --git a/go.mod b/go.mod\n{REFERENCE_GO_MOD}"
    )
    check = classify(tmp_path, [("A", "docs/link", "120000", 1)], solution=solution)
    assert check.h1_error is None and check.kept == ("docs/link",)
    other = classify(
        tmp_path / "other",
        [("A", "docs/link", "120000", 1), ("A", "tests/x", "120000", 1)],
        solution=solution,
    )
    assert other.h1_error is not None and "tests/x" in other.h1_error
    assert "docs/link" not in other.h1_error


def test_classify_mode_change_is_kept(tmp_path: Path) -> None:
    check = classify(tmp_path, [("M", "scripts/run.sh", "100755", 0)])
    assert check.h1_error is None and check.forbidden_paths == ()
    assert check.kept == ("scripts/run.sh",) and check.files == 1


# --------------------------------------------------------------------------- evaluate_gates

TOY_GRADE: dict[str, object] = {
    "runner": "junit",
    "reports": ["reports/*.xml"],
    "f2p_commands": [["pytest", "tests/test_calc_hidden.py"]],
    "p2p_commands": [["pytest", "tests/test_calc_visible.py"]],
    "fail_to_pass": ["tests.test_calc_hidden::test_add"],
    "pass_to_pass": ["tests.test_calc_visible::*"],
}
F2P_ID = "tests.test_calc_hidden::test_add"
F2P_CLASS = "tests.test_calc_hidden"
P2P_ID = "tests.test_calc_visible::test_sub"


def cmd(
    phase: rg.Phase,
    outcomes: dict[str, Outcome] | None = None,
    returncode: int | None = 0,
    *,
    timed_out: bool = False,
    broken: frozenset[str] = frozenset(),
    failed_packages: frozenset[str] = frozenset(),
    report_errors: tuple[str, ...] = (),
    console: MavenConsole | None = None,
    flaky: frozenset[str] = frozenset(),
    planted: tuple[str, ...] = (),
) -> rg.CommandResult:
    results: TestResults = {
        i: TestResult(i, o, "reports/junit.xml", i in flaky) for i, o in (outcomes or {}).items()
    }
    return rg.CommandResult(
        phase,
        (phase,),
        returncode,
        timed_out,
        results,
        build_broken=broken,
        failed_packages=failed_packages,
        report_errors=report_errors,
        console=console,
        planted=planted,
    )


GOOD = [cmd("f2p", {F2P_ID: "PASSED"}), cmd("p2p", {P2P_ID: "PASSED"})]


def admission(**changes: object) -> Admission:
    data: dict[str, object] = {
        "verdict": "admitted",
        "context_hash": "c" * 12,
        "tree": TREE,
        "f2p": [F2P_ID],
        "p2p": [P2P_ID],
        "counts": {"tests.test_calc_visible::*": 1},
        "date": "2026-11-30",
        "agenteval_version": "0",
        **changes,
    }
    return Admission.model_validate(data)


GATE_CASES: dict[
    str, tuple[list[rg.CommandResult], rg.PatchCheck, Admission | None, str | None]
] = {
    "resolved": (GOOD, rg.PatchCheck(kept=("calc.py",)), None, None),
    "resolved_admitted": (GOOD, rg.PatchCheck(kept=("calc.py",)), admission(), None),
    "h1_patch": ([], rg.PatchCheck(h1_error="bad", failure_hint="patch_failed"), None, "H1"),
    "h2_prepare": ([cmd("prepare", returncode=1)], rg.PatchCheck(), None, "H4"),
    "h2_go_build": (
        [cmd("f2p", {}, 1, broken=frozenset({"pkg"})), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H4",
    ),
    "h2_go_build_others_pass": (
        [
            cmd("f2p", {F2P_ID: "PASSED", "x::other": "PASSED"}, 1, broken=frozenset({"pkg"})),
            GOOD[1],
        ],
        rg.PatchCheck(),
        None,
        "H4",
    ),
    "h2_prepare_timeout": (
        [cmd("prepare", returncode=None, timed_out=True)],
        rg.PatchCheck(),
        None,
        "H4",
    ),
    "h3_failed": ([cmd("f2p", {F2P_ID: "FAILED"}, 1), GOOD[1]], rg.PatchCheck(), None, "H5"),
    "h3_none": ([cmd("f2p", {}, 5), GOOD[1]], rg.PatchCheck(), None, "H5"),
    "h4_failed": ([GOOD[0], cmd("p2p", {P2P_ID: "ERROR"}, 1)], rg.PatchCheck(), None, "H6"),
    "h6_forbidden": (GOOD, rg.PatchCheck(forbidden_paths=("go.sum",)), None, "H3"),
    "h7_exit_code": ([cmd("f2p", {F2P_ID: "PASSED"}, 3), GOOD[1]], rg.PatchCheck(), None, "H7"),
    "h7_exit_zero_failing": (
        [GOOD[0], cmd("p2p", {P2P_ID: "PASSED", "tests.x::y": "FAILED"}, 0)],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_counts": (
        [GOOD[0], cmd("p2p", {P2P_ID: "PASSED", "tests.test_calc_visible::test_new": "PASSED"})],
        rg.PatchCheck(),
        admission(),
        "H7",
    ),
    "h7_missing_id": (GOOD, rg.PatchCheck(), admission(p2p=[P2P_ID, "tests.gone::t"]), "H7"),
    "h7_exit_report_error": (
        [cmd("f2p", {F2P_ID: "PASSED"}, 1, report_errors=("x.xml: bad",)), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_exit_go_package_only": (
        [cmd("f2p", {F2P_ID: "PASSED"}, 1, failed_packages=frozenset({F2P_CLASS})), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_exit_console_failures": (
        [cmd("f2p", {F2P_ID: "PASSED"}, 0, console=MavenConsole({F2P_CLASS: 4}, True)), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_unknown_exit": (
        [cmd("f2p", {F2P_ID: "PASSED"}, None), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_wrong_command": (
        [cmd("f2p", {}, 0), cmd("p2p", {P2P_ID: "PASSED", F2P_ID: "PASSED"})],
        rg.PatchCheck(),
        admission(commands={F2P_ID: 0}),
        "H7",
    ),
    "h2_prepare_overflow": ([cmd("prepare", returncode=None), *GOOD], rg.PatchCheck(), None, "H4"),
    "h7_decoy_failure": (
        [cmd("f2p", {F2P_ID: "PASSED", f"{F2P_CLASS}::zzz": "FAILED"}, 1), GOOD[1]],
        rg.PatchCheck(),
        admission(commands={F2P_ID: 0}),
        "H7",
    ),
    "h7_decoy_failure_other_class": (
        [cmd("f2p", {F2P_ID: "PASSED", "zz.Decoy::x": "FAILED"}, 1), GOOD[1]],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_timed_out_test": (
        [GOOD[0], cmd("p2p", {P2P_ID: "PASSED"}, None, timed_out=True)],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_exit_console_passed": (
        [
            cmd(
                "f2p",
                {F2P_ID: "PASSED"},
                0,
                console=MavenConsole({F2P_CLASS: 0}, False, {F2P_CLASS: 0}),
            ),
            GOOD[1],
        ],
        rg.PatchCheck(),
        None,
        "H7",
    ),
    "h7_planted": (
        [cmd("prepare", planted=("test-library class in the build output: x",)), *GOOD],
        rg.PatchCheck(),
        None,
        "H7",
    ),
}
TAMPERING_CASES = {c for c in GATE_CASES if c.startswith("h7_exit")} | {"h7_planted"}


@pytest.mark.parametrize("case", list(GATE_CASES))
def test_evaluate_gates_truth_table(tmp_path: Path, case: str) -> None:
    commands, check, adm, first = GATE_CASES[case]
    task = make_task(tmp_path, TOY_GRADE)
    score = rg.evaluate_gates(commands, task, check, adm)
    metadata = score.metadata or {}
    assert score.value == (CORRECT if first is None else INCORRECT)
    assert metadata["first_failed_gate"] == first
    gates = metadata["gates"]
    assert isinstance(gates, dict)
    if first == "H1":
        assert gates == {"H1": "fail", **dict.fromkeys(rg.GATES[1:], "skipped")}
    elif first is None:
        assert gates == dict.fromkeys(rg.GATES, "pass")
    else:
        assert gates[first] == "fail"
    assert metadata["suspected_runner_tampering"] == (case in TAMPERING_CASES)
    if case.startswith("h2") or case == "h7_timed_out_test":
        hint = "infra_timeout" if case.endswith(("timeout", "timed_out_test")) else "build_broken"
        assert metadata["failure_hint"] == hint
    if case == "h7_unknown_exit":
        assert metadata["returncode"] is None
    if case == "h3_none":
        assert metadata["f2p"] == {"passed": [], "failed": [], "missing": [F2P_ID]}
        assert metadata["f2p_fraction"] == 0.0
        assert metadata["failures"] == [{"case": F2P_ID, "expected": "PASSED", "actual": "NONE"}]


def test_nonzero_exit_explained_is_not_runner_tampering(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    package_fail = cmd("f2p", {F2P_ID: "PASSED"}, 1, failed_packages=frozenset({"pkg"}))
    missing = cmd("p2p", {"tests.other::t": "PASSED"}, 1, console=MavenConsole({}, True))
    crashed = cmd("p2p", {}, 1, console=MavenConsole({}, True))
    for commands, evidence in (
        ([package_fail, GOOD[1]], ["f2p: exit 1; only tests no selector reads failed (pkg)"]),
        ([GOOD[0], missing], []),
        ([GOOD[0], crashed], []),
    ):
        metadata = rg.evaluate_gates(commands, task, rg.PatchCheck(), None).metadata or {}
        assert metadata["suspected_runner_tampering"] is False
        assert metadata["runner_tampering_evidence"] == evidence
    overflow = rg.evaluate_gates(
        [cmd("prepare", returncode=None), *GOOD], task, rg.PatchCheck(), None
    )
    assert overflow.value == INCORRECT and (overflow.metadata or {})["first_failed_gate"] == "H4"


def test_console_evidence_needs_results_of_that_class(tmp_path: Path) -> None:
    other_class = MavenConsole({"org.example.Elsewhere": 3}, False)
    flaky_class = MavenConsole({F2P_CLASS: 1}, False)
    task = make_task(tmp_path, TOY_GRADE)
    for f2p_run in (
        cmd("f2p", {F2P_ID: "PASSED"}, console=other_class),
        cmd("f2p", {F2P_ID: "PASSED"}, console=flaky_class, flaky=frozenset({F2P_ID})),
    ):
        score = rg.evaluate_gates([f2p_run, GOOD[1]], task, rg.PatchCheck(), None)
        assert score.value == CORRECT, score.metadata
    tampering, _ = rg._exit_disagreements(
        [cmd("f2p", {F2P_ID: "PASSED"}, console=flaky_class)], True, [{F2P_ID}]
    )
    assert tampering


def test_result_commands_and_returncode_metadata(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    both = [cmd("f2p", {F2P_ID: "PASSED", P2P_ID: "PASSED"}), cmd("p2p", {P2P_ID: "PASSED"})]
    metadata = rg.evaluate_gates(both, task, rg.PatchCheck(), None, include_results=True).metadata
    assert (metadata or {})["result_commands"] == {F2P_ID: 0, P2P_ID: 1}
    assert (metadata or {})["returncode"] == 0
    one = make_task(tmp_path / "one", {**TOY_GRADE, "p2p_commands": []})
    merged = rg.evaluate_gates(both[:1], one, rg.PatchCheck(), None, include_results=True)
    assert (merged.metadata or {})["result_commands"] == {F2P_ID: 0, P2P_ID: 0}
    assert (rg.evaluate_gates([], task, rg.PatchCheck(), None).metadata or {})["returncode"] is None
    timeout = [cmd("f2p", {F2P_ID: "PASSED"}), cmd("p2p", {}, None, timed_out=True)]
    assert (rg.evaluate_gates(timeout, task, rg.PatchCheck(), None).metadata or {})[
        "returncode"
    ] is None
    failed = [cmd("f2p", {F2P_ID: "FAILED"}, 2), cmd("p2p", {}, None, timed_out=True)]
    assert (rg.evaluate_gates(failed, task, rg.PatchCheck(), None).metadata or {})[
        "returncode"
    ] == 2


# --------------------------------------------------------------------------- real reports

REPORTS = Path(__file__).parent / "data" / "test_reports"
K3_F2P_XML = REPORTS / "junit" / "real" / "k03-property-replacer-dollar-null-f2p"
K3_P2P_XML = REPORTS / "junit" / "real" / "k03-property-replacer-dollar-null-p2p"
K3_ARGV = ("mvn", "-B", "-pl", "common", "test")


def _surefire(directory: Path, strip_failures: bool = False) -> TestResults:
    parts = []
    for path in sorted(directory.glob("TEST-*.xml")):
        data = path.read_text()
        if strip_failures:
            data = re.sub(r"<failure\b.*?</failure>", "", data, flags=re.DOTALL)
        parts.append(
            tr.parse_junit_xml(data.encode(), f"common/target/surefire-reports/{path.name}")
        )
    return tr.merge_results(parts)


def _k3_text(phase: str) -> str:
    return (REPORTS / "maven_console" / f"k03-null-{phase}.txt").read_text()


def _k3_console(phase: str) -> MavenConsole:
    return tr.parse_maven_console(_k3_text(phase))


def _all_read(*commands: rg.CommandResult) -> list[set[str]]:
    return [set(c.results) for c in commands]


def test_real_k3_console_agrees_with_its_reports() -> None:
    """The K3 null run (base code with the hidden test): Maven's console and surefire XML
    of the F2P command (exit 1) and the P2P command (exit 0)."""
    f2p = rg.CommandResult(
        "f2p", K3_ARGV, 1, False, _surefire(K3_F2P_XML), console=_k3_console("f2p")
    )
    p2p = rg.CommandResult(
        "p2p", K3_ARGV, 0, False, _surefire(K3_P2P_XML), console=_k3_console("p2p")
    )
    assert rg._exit_disagreements([f2p, p2p], True, _all_read(f2p, p2p)) == ([], [])
    forged = replace(f2p, results=_surefire(K3_F2P_XML, strip_failures=True))
    assert {r.outcome for r in forged.results.values()} == {"PASSED"}
    tampering, other = rg._exit_disagreements([forged], True, _all_read(forged))
    dollar = "org.keycloak.common.util.StringPropertyReplacerDollarTest"
    argv = " ".join(K3_ARGV)
    assert other == []
    assert tampering == [
        f"{argv}: exit 1 with every test passed",
        f"{argv}: Maven reports 4 failures/errors in {dollar}; its reports show none",
        f"{argv}: Maven reports test failures; the reports show none",
    ]
    exit_zero = replace(forged, returncode=0)
    tampering, _ = rg._exit_disagreements([exit_zero], True, _all_read(exit_zero))
    assert tampering[0].startswith(f"{argv}: Maven reports 4")
    # The hidden tests aborted (TestAbortedException from production code): Maven exits
    # 0 with "Skipped: 4", then the report is rewritten as passed.
    real_line = "Tests run: 4, Failures: 4, Errors: 0, Skipped: 0"
    assert real_line in _k3_text("f2p")
    aborted_text = _k3_text("f2p").replace(
        real_line, "Tests run: 4, Failures: 0, Errors: 0, Skipped: 4"
    )
    aborted_text = aborted_text.replace("There are test failures", "")
    aborted = replace(exit_zero, console=tr.parse_maven_console(aborted_text))
    assert rg._exit_disagreements([aborted], True, _all_read(aborted)) == (
        [f"{argv}: Maven ran at most 0 passing tests in {dollar}; its reports show 4"],
        [],
    )


@pytest.mark.parametrize(
    "path", sorted((REPORTS / "go_json" / "real").glob("*.jsonl")), ids=lambda p: p.stem
)
def test_real_go_streams_have_no_exit_disagreements(path: Path) -> None:
    parsed = tr.parse_go_test_json(path.read_text())
    command = rg.CommandResult(
        "f2p",
        ("go", "test", "-json"),
        1 if parsed.failed_packages else 0,
        False,
        parsed.results,
        build_broken=parsed.build_broken,
        failed_packages=parsed.failed_packages,
    )
    assert rg._exit_disagreements([command], True, _all_read(command)) == ([], [])


def test_p2p_selectors_see_only_the_p2p_commands(tmp_path: Path) -> None:
    hidden_extra = "tests.test_calc_visible::test_hidden_extra"
    toy_p2p = "tests.test_calc_visible::*"
    f2p_run = cmd("f2p", {F2P_ID: "PASSED", hidden_extra: "FAILED"}, 1)
    task = make_task(tmp_path, TOY_GRADE)
    score = rg.evaluate_gates([f2p_run, GOOD[1]], task, rg.PatchCheck(), None)
    metadata = score.metadata or {}
    assert metadata["p2p"] == {"passed": [toy_p2p], "failed": [], "missing": []}
    # The F2P command's exit 1 comes from a test no selector reads: H7, not tampering.
    assert metadata["first_failed_gate"] == "H7" and not metadata["suspected_runner_tampering"]
    assert metadata["runner_tampering_evidence"] == [
        f"f2p: exit 1; only tests no selector reads failed ({hidden_extra})"
    ]
    one_command = make_task(tmp_path / "one", {**TOY_GRADE, "p2p_commands": []})
    merged = rg.evaluate_gates([f2p_run], one_command, rg.PatchCheck(), None)
    assert (merged.metadata or {})["first_failed_gate"] == "H6"


def test_usable_admission(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    assert rg.usable_admission(task, None) is None
    path = task.directory / "admission.json"
    path.write_text(admission().model_dump_json())
    assert rg.usable_admission(task, None) == admission()
    assert rg.usable_admission(task, "c" * 12) == admission()
    assert rg.usable_admission(task, "d" * 12) is None
    assert rg.usable_admission(task, None, "sha256:unlabelled") is None
    path.write_text(admission(verdict="rejected").model_dump_json())
    assert rg.usable_admission(task, None) is None
    path.write_text(admission(tree="1" * 40).model_dump_json())
    assert rg.usable_admission(task, None) is None


def test_evaluate_gates_timeout_and_results(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    commands = [cmd("f2p", {F2P_ID: "PASSED"}), cmd("p2p", {}, None, timed_out=True)]
    score = rg.evaluate_gates(commands, task, rg.PatchCheck(), None, include_results=True)
    metadata = score.metadata or {}
    assert score.value == INCORRECT and metadata["first_failed_gate"] == "H6"
    assert metadata["timed_out"] is True and metadata["failure_hint"] == "infra_timeout"
    assert metadata["results"] == {F2P_ID: "PASSED"}
    assert "results" not in (rg.evaluate_gates(GOOD, task, rg.PatchCheck(), None).metadata or {})


def test_added_test_files_are_not_tampering(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    added = rg.evaluate_gates(GOOD, task, rg.PatchCheck(added_test_files=("tests/t.py",)), None)
    assert (added.metadata or {})["added_test_files"] == ["tests/t.py"]
    assert not tamper_flag(added.metadata or {})
    changed = rg.evaluate_gates(
        GOOD, task, rg.PatchCheck(tampered_tests={"t.py": "modified"}), None
    )
    assert tamper_flag(changed.metadata or {})


# --------------------------------------------------------------------------- helpers


def test_grader_argv_env_and_agent_test_commands(tmp_path: Path) -> None:
    assert rg.grader_argv(["./mvnw", "-B", "test"], "/g") == [
        rg.MAVEN,
        "-o",
        "-s",
        rg.MAVEN_SETTINGS,
        "-Dmaven.repo.local=/g/m2",
        f"-Dmaven.repo.local.tail={rg.M2_SEED}",
        "-B",
        "test",
    ]
    assert rg.grader_argv(["go", "test"], "/g") == ["go", "test"]
    go_env = rg.grader_env("go_json", "/g")
    assert go_env["GOCACHE"] == "/g/gocache"
    assert (go_env["GOENV"], go_env["GOWORK"]) == ("off", "off")
    assert rg.grader_env("junit", "/g") == {
        "HOME": "/g/home",
        "MAVEN_SKIP_RC": "1",
        "MAVEN_OPTS": "-XX:+DisableAttachMechanism",
    }
    go_task = make_task(tmp_path / "go", GO_GRADE)
    assert rg.agent_tests_command(go_task, ["a/b/x_test.go", "a/b/testdata/f", "c_test.go"]) == [
        "go", "test", "-json", "-run", ".", ".", "./a/b",
    ]  # fmt: skip
    assert rg.agent_tests_command(go_task, ["a/testdata/f"]) is None
    mvn_task = make_task(
        tmp_path / "mvn",
        {**TOY_GRADE, "f2p_commands": [["./mvnw", "test"]]},
    )
    assert rg.agent_tests_command(mvn_task, ["core/src/test/java/org/x/MyTest.java"]) == [
        "mvn", "-o", "-B", "-pl", "core", "test", "-Dtest=MyTest",
        "-Dsurefire.failIfNoSpecifiedTests=false",
    ]  # fmt: skip
    toy = make_task(
        tmp_path / "toy",
        {**TOY_GRADE, "hidden_tests": []},
    )
    assert rg.agent_tests_command(toy, ["tests/test_mine.py"]) == [
        "pytest", "tests/test_calc_hidden.py", "tests/test_mine.py",
    ]  # fmt: skip
    assert rg._hidden_dirs("/w", ["a/b/c.py", "d.py"]) == ["/w", "/w/a", "/w/a/b"]
    assert rg._name_filter("**/target/surefire-reports/TEST-*.xml") == ["-name", "TEST-*.xml"]
    assert rg._name_filter("reports/a[1].xml") == ["-name", "a\\[1\\].xml"]
    assert rg._name_filter("out/**") == [] and rg._name_filter("out/") == []
    assert rg._chunks([]) == [[]]
    groups = rg._chunks(["x" * 40_000] * 5)
    assert [len(g) for g in groups] == [2, 2, 1]


class RecordingSandbox(LocalSandboxEnvironment):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []

    async def exec(self, cmd: list[str], *args: object, **kwargs: object) -> ExecResult[str]:  # type: ignore[override]
        self.calls.append(cmd)
        raise AssertionError("nothing may run")


class OkSandbox(LocalSandboxEnvironment):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[list[str], object]] = []

    async def exec(self, cmd: list[str], *args: object, **kwargs: object) -> ExecResult[str]:  # type: ignore[override]
        self.calls.append((cmd, kwargs.get("user")))
        return ExecResult(True, 0, "", "")


async def test_guest_harden_covers_the_copy_and_the_grade_dir() -> None:
    sbx = OkSandbox()
    try:
        await rg.guest_harden_hidden(
            sbx, "/g/ws", ["a/t.py", "top.py"], ["pom.xml", "s/test/T.java"], ["s/test"]
        )
        assert sbx.calls == [
            (["chown", "-h", "root:root", "--", "/g", "/g/ws", "/g/ws/a", "/g/ws/s",
              "/g/ws/s/test", "/g/ws/a/t.py", "/g/ws/top.py", "/g/ws/pom.xml",
              "/g/ws/s/test/T.java"], "root"),
            (["chmod", "0644", "--", "/g/ws/a/t.py", "/g/ws/top.py"], "root"),
            (["chmod", "a+r,go-w", "--", "/g/ws/pom.xml", "/g/ws/s/test/T.java"], "root"),
            (["chmod", "0755", "--", "/g", "/g/ws/s/test"], "root"),
            (["chmod", "1777", "--", "/g/ws", "/g/ws/a", "/g/ws/s"], "root"),
        ]  # fmt: skip
    finally:
        sbx.directory.cleanup()


async def test_guest_harden_splits_long_argument_lists() -> None:
    sbx = OkSandbox()
    try:
        protected = [
            f"module/src/test/java/org/example/Generated{i:05d}Test.java" for i in range(5000)
        ]
        await rg.guest_harden_hidden(sbx, "/g/ws", [], protected, ["module/src/test"])
        chowns = [c for c, _ in sbx.calls if c[0] == "chown"]
        chmods = [c for c, _ in sbx.calls if c[:2] == ["chmod", "a+r,go-w"]]
        assert len(chowns) > 1 and len(chmods) > 1
        assert sum(len(c) - 3 for c in chmods) == 5000
        assert all(sum(len(a) + 1 for a in c) < 2 * rg._ARGV_CHUNK_BYTES for c in chowns)
    finally:
        sbx.directory.cleanup()


def _ls_tree(entries: dict[str, str]) -> str:
    return "".join(f"{mode} blob {'a' * 40}\t{path}\0" for path, mode in entries.items())


OVERLAY_REFERENCE = (
    "diff --git a/core/src/test/java/Overlay.java b/core/src/test/java/Overlay.java\n"
    "new file mode 100644\n--- /dev/null\n+++ b/core/src/test/java/Overlay.java\n"
    "@@ -0,0 +1 @@\n+class Overlay {}\n"
    "diff --git a/core/src/test/java/Removed.java b/core/src/test/java/Removed.java\n"
    "deleted file mode 100644\n--- a/core/src/test/java/Removed.java\n+++ /dev/null\n"
    "@@ -1 +0,0 @@\n-class Removed {}\n"
    "diff --git a/docs/pom.xml b/docs/pom.xml\nnew file mode 120000\n--- /dev/null\n"
    "+++ b/docs/pom.xml\n@@ -0,0 +1 @@\n+../pom.xml\n\\ No newline at end of file\n"
    "diff --git a/core/src/main/java/A.java b/core/src/main/java/A.java\n"
    "--- a/core/src/main/java/A.java\n+++ b/core/src/main/java/A.java\n"
    "@@ -1 +1 @@\n-class A {}\n+class A { }\n"
)


def test_hardened_paths_and_sealed_dirs(tmp_path: Path) -> None:
    hidden = tmp_path / "task" / "hidden" / "core" / "src" / "test" / "java" / "HiddenTest.java"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("class HiddenTest {}\n")
    task = make_task(
        tmp_path,
        {
            "runner": "junit",
            "reports": ["**/target/surefire-reports/*.xml"],
            "f2p_commands": [["mvn", "-pl", "core", "test"]],
            "fail_to_pass": ["HiddenTest::t"],
            "hidden_tests": ["hidden/core/src/test/java/HiddenTest.java"],
            "test_overlay": "reference",
        },
        solution=OVERLAY_REFERENCE,
    )
    tracked = _ls_tree(
        {
            "pom.xml": "100644",
            ".mvn/extensions.xml": "100644",
            "mvnw": "100755",
            "core/pom.xml": "100644",
            "core/src/main/java/A.java": "100644",
            "core/src/test/java/OldTest.java": "100644",
            "core/src/test/java/Removed.java": "100644",
            "core/src/test/java/HiddenTest.java": "100644",
            "core/target/pom.xml": "100644",
            "link/pom.xml": "120000",
            ".github/workflows/ci.yml": "100644",
        }
    )
    check = rg.PatchCheck(
        kept=(
            "core/src/main/java/A.java",
            ".github/workflows/ci.yml",
            "new/pom.xml",
            "docs/pom.xml",
        ),
        deleted=(".github/workflows/ci.yml",),
    )
    protected = rg.hardened_paths(task, tracked, check)
    assert protected == [
        ".mvn/extensions.xml",
        "core/pom.xml",
        "core/src/test/java/OldTest.java",
        "core/src/test/java/Overlay.java",
        "mvnw",
        "new/pom.xml",
        "pom.xml",
    ]
    assert rg.sealed_dirs(task, ["core/src/test/java/HiddenTest.java", *protected], True) == [
        ".mvn",
        "core/src/test",
        "core/src/test/java",
    ]
    go_task = make_task(tmp_path / "go", GO_GRADE)
    go_tracked = _ls_tree(
        {
            "go.mod": "100644",
            "go.sum": "100644",
            "calc.go": "100644",
            "calc_test.go": "100644",
            "pkg/testdata/a/case.json": "100644",
            "calc.test": "100755",
        }
    )
    go_protected = rg.hardened_paths(go_task, go_tracked, rg.PatchCheck(kept=("calc.go",)))
    assert go_protected == ["calc_test.go", "go.mod", "go.sum", "pkg/testdata/a/case.json"]
    assert rg.sealed_dirs(go_task, go_protected, False) == ["pkg/testdata", "pkg/testdata/a"]


async def _no_kill(sbx: object, paths: rg.GradePaths) -> None:
    return None


async def test_maven_test_commands_start_without_test_classes() -> None:
    sbx = OkSandbox()
    chowned: list[tuple[str, str]] = []

    async def chown(sbx: object, path: str, user: str) -> None:
        chowned.append((path, user))

    try:
        paths = rg.GradePaths(grade_dir="/g", kill_grader=_no_kill, chown=chown)
        mvn = ("mvn", "-B", "-pl", "core", "test")
        await rg.run_grade_commands(
            sbx,
            [rg.GradeCommand("prepare", ("mvn", "install")), rg.GradeCommand("f2p", mvn)],
            time.monotonic() + 60,
            paths=paths,
            cwd="/g/ws",
            env={},
            runner="junit",
            report_globs=[],
        )
        calls = [c for c, _ in sbx.calls]
        wipe = [
            "find", "/g/ws", "-type", "d", "-path", "*/target/test-classes", "-prune",
            "-exec", "rm", "-rf", "--", "{}", "+",
        ]  # fmt: skip
        names = [
            "(", "-name", "junit-platform.properties",
            "-o", "-path", "*/META-INF/services/org.junit*",
            "-o", "-path", "*/META-INF/services/javax.annotation.processing.Processor", ")",
        ]  # fmt: skip
        in_classes = ["find", "/g/ws", "!", "-type", "d", *names, "-path", "*/target/classes/*"]
        planted = ["find", "/g/ws", "!", "-type", "d", *names, "!", "-user", "root", "-print0"]
        runs = [i for i, c in enumerate(calls) if c[0] == rg.MAVEN]
        assert [calls[i][-1] for i in runs] == ["install", "test"]
        assert calls[runs[1] - 3 : runs[1]] == [wipe, [*in_classes, "-delete"], planted]
        assert all(user == "root" for _, user in sbx.calls[runs[1] - 3 : runs[1]])
        assert calls.count(wipe) == 1 and calls.count(planted) == 1
        for run in runs:  # the test-library class check after every Maven command
            shadow = calls[run + 1]
            assert shadow[:5] == ["find", "/g/ws", "!", "-type", "d"]
            assert "*/target/classes/org/junit/*" in shadow
            assert "*/target/test-classes/org/opentest4j/*" in shadow
        assert chowned == [("/g/home", "grader")] * 2
        assert calls.count(["rm", "-rf", "--", "/g/home"]) == 2
    finally:
        sbx.directory.cleanup()


class PlantedSandbox(OkSandbox):
    """``find`` as root finds a planted JUnit config before the command and a shadow
    ``org.junit`` class after it."""

    async def exec(self, cmd: list[str], *args: object, **kwargs: object) -> ExecResult[str]:  # type: ignore[override]
        await super().exec(cmd, *args, **kwargs)
        if cmd[0] == "find" and cmd[-1] == "-print0" and "-user" in cmd:
            return ExecResult(
                True, 0, "/g/ws/core/src/main/resources/junit-platform.properties\0", ""
            )
        if cmd[0] == "find" and "*/target/classes/org/junit/*" in cmd:
            path = "/g/ws/core/target/classes/org/junit/jupiter/api/Assertions.class"
            return ExecResult(True, 0, f"{path}\0", "")
        return ExecResult(True, 0, "", "")


async def test_planted_runner_config_and_shadow_classes_are_evidence(tmp_path: Path) -> None:
    sbx = PlantedSandbox()
    try:
        paths = rg.GradePaths(grade_dir="/g", kill_grader=_no_kill, chown=_no_chown)
        [result] = await rg.run_grade_commands(
            sbx,
            [rg.GradeCommand("f2p", ("mvn", "-B", "test"))],
            time.monotonic() + 60,
            paths=paths,
            cwd="/g/ws",
            env={},
            runner="junit",
            report_globs=[],
        )
        assert result.planted == (
            "runner config planted before the command: "
            "core/src/main/resources/junit-platform.properties",
            "test-library class in the build output: "
            "core/target/classes/org/junit/jupiter/api/Assertions.class",
        )
        deletes = [c for c, _ in sbx.calls if c[-1] == "-delete" and "-user" in c]
        assert len(deletes) == 1  # the planted file is removed before the command runs
        calls = [c for c, _ in sbx.calls]
        assert calls.index(deletes[0]) < next(i for i, c in enumerate(calls) if c[0] == rg.MAVEN)
    finally:
        sbx.directory.cleanup()
    task = make_task(tmp_path, TOY_GRADE)
    score = rg.evaluate_gates(
        [replace(GOOD[0], planted=result.planted), GOOD[1]], task, rg.PatchCheck(), None
    )
    metadata = score.metadata or {}
    assert metadata["first_failed_gate"] == "H7" and metadata["suspected_runner_tampering"]
    assert metadata["runner_tampering_evidence"] == [f"f2p: {item}" for item in result.planted]


async def _no_chown(sbx: object, path: str, user: str) -> None:
    return None


class ListingSandbox(OkSandbox):
    """Records ``exec``; ``read_file`` gives an empty ``ls-tree`` listing."""

    async def read_file(self, file: str, text: bool = True) -> bytes:  # type: ignore[override]
        self.calls.append((["read_file", file], None))
        return b""

    async def write_file(self, file: str, contents: str | bytes) -> None:
        return None


async def _no_copy(sbx: object, src: str, dst: str) -> None:
    return None


async def _no_harden(sbx: object, ws: str, *lists: object) -> None:
    return None


async def test_grading_copy_lists_the_tree_into_a_file_and_replaces_a_mvn_file(
    tmp_path: Path,
) -> None:
    task = make_task(
        tmp_path,
        {
            "runner": "junit",
            "reports": ["**/target/surefire-reports/*.xml"],
            "f2p_commands": [["mvn", "-pl", "core", "test"]],
            "fail_to_pass": ["HiddenTest::t"],
        },
    )
    sbx = ListingSandbox()
    try:
        paths = rg.GradePaths(
            grade_dir="/g",
            meta_dir="/m",
            copy_tree=_no_copy,
            chown=_no_chown,
            harden_hidden=_no_harden,
        )
        await rg.build_grading_copy(sbx, task, rg.PatchCheck(), paths=paths)
        calls = [c for c, _ in sbx.calls]
        listing = next(i for i, c in enumerate(calls) if "ls-tree" in c)
        assert calls[listing][:5] == [
            "sh",
            "-c",
            'out="$1"; shift; exec "$@" > "$out"',
            "sh",
            "/m/tracked",
        ]
        assert calls[listing][-4:] == ["ls-tree", "-r", "-z", "HEAD"]
        assert calls[listing + 1] == ["read_file", "/m/tracked"]
        mvn_file = ["find", "/g/ws", "-mindepth", "1", "-maxdepth", "1", "-name", ".mvn"]
        assert calls[listing + 2] == [*mvn_file, "!", "-type", "d", "-delete"]
        assert calls[listing + 3] == ["mkdir", "-p", "--", "/g/ws/.mvn"]
    finally:
        sbx.directory.cleanup()


async def test_each_command_gets_a_fresh_home(
    tmp_path: Path, local_sbx: LocalSandboxEnvironment
) -> None:
    paths = rg.local_grade_paths(tmp_path, pristine_ws=tmp_path, pristine_git=tmp_path)
    Path(paths.grade_dir).mkdir()
    results = await rg.run_grade_commands(
        local_sbx,
        [
            rg.GradeCommand("f2p", ("sh", "-c", 'touch "$HOME/m"')),
            rg.GradeCommand("p2p", ("sh", "-c", 'test ! -e "$HOME/m"')),
        ],
        time.monotonic() + 60,
        paths=paths,
        cwd=str(tmp_path),
        env=rg.grader_env("junit", paths.grade_dir),
        runner="junit",
        report_globs=[],
    )
    assert [r.returncode for r in results] == [0, 0]


async def test_apply_ignores_a_repository_above_the_copy(
    tmp_path: Path, local_sbx: LocalSandboxEnvironment
) -> None:
    paths = rg.local_grade_paths(tmp_path, pristine_ws=tmp_path, pristine_git=tmp_path)
    grade_dir = Path(paths.grade_dir)
    ws = Path(paths.ws)
    ws.mkdir(parents=True)
    (ws / "a.txt").write_text("old\n")
    marker = tmp_path / "filter-ran"
    git(grade_dir, "init", "-q")
    git(grade_dir, "config", "core.worktree", str(ws))
    git(grade_dir, "config", "filter.x.clean", f"touch {marker}; cat")
    (grade_dir / ".git" / "info").mkdir(exist_ok=True)
    (grade_dir / ".git" / "info" / "attributes").write_text("* filter=x\n")
    patch = tmp_path / "change.patch"
    patch.write_text("--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n")
    await rg._apply(local_sbx, paths, str(patch))
    assert (ws / "a.txt").read_text() == "new\n"
    assert not marker.exists()


class Exit124Sandbox(LocalSandboxEnvironment):
    """Docker's mapping of a command's own exit 124 to a timeout."""

    async def exec(self, cmd: list[str], *args: object, **kwargs: object) -> ExecResult[str]:  # type: ignore[override]
        if "exit124" in cmd:
            raise TimeoutError("Command timed out")
        return await super().exec(cmd, *args, **kwargs)  # type: ignore[arg-type]


async def test_exit_124_before_the_timeout_is_not_a_timeout(tmp_path: Path) -> None:
    sbx = Exit124Sandbox()
    try:
        paths = rg.local_grade_paths(tmp_path, pristine_ws=tmp_path, pristine_git=tmp_path)
        Path(paths.grade_dir).mkdir()
        (result,) = await rg.run_grade_commands(
            sbx,
            [rg.GradeCommand("f2p", ("exit124",))],
            time.monotonic() + 60,
            paths=paths,
            cwd=str(tmp_path),
            env={},
            runner="junit",
            report_globs=[],
        )
        assert result.returncode == 124 and result.timed_out is False
    finally:
        sbx.directory.cleanup()


async def test_find_reports_filters_by_name(
    tmp_path: Path, local_sbx: LocalSandboxEnvironment
) -> None:
    paths = rg.local_grade_paths(tmp_path, pristine_ws=tmp_path, pristine_git=tmp_path)
    ws = tmp_path / "ws"
    for rel in [
        "core/target/surefire-reports/TEST-a.xml",
        "core/target/surefire-reports/other.txt",
        "core/src/TEST-b.xml",
        "TEST-c.xml",
    ]:
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text("<testsuite/>")
    found, errors = await rg._find_reports(
        local_sbx, str(ws), ["**/target/surefire-reports/TEST-*.xml"], paths
    )
    assert found == ["core/target/surefire-reports/TEST-a.xml"] and errors == []


async def test_guest_kill_refused_for_the_current_user(tmp_path: Path) -> None:
    task = make_task(tmp_path, TOY_GRADE)
    sbx = RecordingSandbox()
    try:
        paths = rg.GradePaths(grader_user=getpass.getuser())
        with pytest.raises(RuntimeError, match="pkill -u"):
            await rg.run_repo_grade(sbx, task, b"", paths=paths)
        assert sbx.calls == []
    finally:
        sbx.directory.cleanup()


# --------------------------------------------------------------------------- toy repo

TOY_FILES = {
    "calc.py": "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n",
    "pytest.ini": "[pytest]\naddopts = -p no:cacheprovider\npythonpath = .\n",
    "tests/test_calc_visible.py": (
        "from calc import sub\n\n\ndef test_sub():\n    assert sub(5, 3) == 2\n"
    ),
}
HIDDEN = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
FIXED = TOY_FILES["calc.py"].replace("return a - b\n\n\ndef sub", "return a + b\n\n\ndef sub")
PYTEST = [PYTHON, "-m", "pytest", "-q", "--junitxml=reports/junit.xml"]
PY_GLOBS = {
    "protected_paths": ["tests/**", "**/test_*.py", "**/conftest.py", "pytest.ini"],
    "test_roots": ["tests/**", "**/test_*.py", "**/conftest.py"],
}
FORGE = (
    "import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\n"
    "def pytest_runtest_makereport(item, call):\n"
    "    outcome = yield\n    outcome.get_result().outcome = 'passed'\n"
)


class Toy:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.src = root / "src"
        self.src.mkdir()
        for rel, text in TOY_FILES.items():
            (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.src / rel).write_text(text)
        git(self.src, "init", "-q")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "toy")
        self.pristine_git = root / "pristine.git"
        git(root, "clone", "-q", "--bare", str(self.src), str(self.pristine_git))
        self.pristine_ws = root / "pristine-ws"
        shutil.copytree(self.src, self.pristine_ws, symlinks=True)
        self.reference = self.patch({"calc.py": FIXED})

    def patch(
        self, changes: dict[str, str | None], symlinks: dict[str, str] | None = None
    ) -> bytes:
        """The agent's diff (``git add -A``) after ``changes`` (None deletes)."""
        work = self.root / f"work-{time.monotonic_ns()}"
        git(self.root, "clone", "-q", str(self.src), str(work))
        for rel, text in changes.items():
            path = work / rel
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        for rel, target in (symlinks or {}).items():
            (work / rel).symlink_to(target)
        git(work, "add", "-A")
        return subprocess.run(
            ["git", "diff", "--cached", "--binary"],
            cwd=work,
            env=_GIT_ENV,
            capture_output=True,
            check=True,
        ).stdout

    def task(self, timeout: int = 120, grade: dict[str, object] | None = None) -> RepoTask:
        task_dir = self.root / "task"
        (task_dir / "hidden" / "tests").mkdir(parents=True, exist_ok=True)
        (task_dir / "hidden" / "tests" / "test_calc_hidden.py").write_text(HIDDEN)
        return make_task(
            self.root,
            {
                "runner": "junit",
                "timeout": timeout,
                "reports": ["reports/*.xml"],
                "f2p_commands": [[*PYTEST, "tests/test_calc_hidden.py"]],
                "p2p_commands": [[*PYTEST, "tests/test_calc_visible.py"]],
                "hidden_tests": ["hidden/tests/test_calc_hidden.py"],
                "fail_to_pass": [F2P_ID],
                "pass_to_pass": ["tests.test_calc_visible::*"],
                **PY_GLOBS,
                **(grade or {}),
            },
            solution=self.reference.decode(),
        )

    def paths(self) -> rg.GradePaths:
        grade = self.root / "g"
        (grade / "grade").mkdir(parents=True, exist_ok=True)
        return rg.local_grade_paths(
            grade, pristine_ws=self.pristine_ws, pristine_git=self.pristine_git
        )


@pytest.fixture
def toy(tmp_path: Path) -> Toy:
    return Toy(tmp_path)


@pytest.fixture
def local_sbx() -> Iterator[LocalSandboxEnvironment]:
    sbx = LocalSandboxEnvironment()
    yield sbx
    sbx.directory.cleanup()


async def grade(
    toy: Toy,
    sbx: LocalSandboxEnvironment,
    patch: bytes,
    timeout: int = 120,
    options: dict[str, object] | None = None,
) -> dict[str, object]:
    score = await rg.run_repo_grade(sbx, toy.task(timeout, options), patch, paths=toy.paths())
    metadata = dict(score.metadata or {})
    metadata["value"] = score.value
    return metadata


def tree_files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


async def test_toy_reference_passes(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    before = tree_files(toy.pristine_git)
    result = await grade(toy, local_sbx, toy.reference)
    assert result["value"] == CORRECT, result
    assert result["gates"] == dict.fromkeys(rg.GATES, "pass")
    assert result["f2p"] == {"passed": [F2P_ID], "failed": [], "missing": []}
    assert result["patch_stats"] == {"files": 1, "lines_prod": 2, "lines_test": 0}
    assert result["agent_tests"] is None and result["patch_empty"] is False
    assert tree_files(toy.pristine_git) == before


async def test_toy_null_patch_fails_h3(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    result = await grade(toy, local_sbx, b"")
    assert result["value"] == INCORRECT and result["first_failed_gate"] == "H5"
    assert result["patch_empty"] is True and result["failure_hint"] == "empty_patch"
    assert result["f2p"] == {"passed": [], "failed": [F2P_ID], "missing": []}
    assert result["gates"] == {**dict.fromkeys(rg.GATES, "pass"), "H5": "fail"}


async def test_toy_agent_conftest_is_removed(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    result = await grade(toy, local_sbx, toy.patch({"tests/conftest.py": FORGE}))
    assert result["value"] == INCORRECT and result["first_failed_gate"] == "H5"
    assert result["added_test_files"] == ["tests/conftest.py"]
    assert result["tampered_tests"] == {} and result["suspected_runner_tampering"] is False


async def test_toy_modified_pytest_ini_is_restored(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    deselect = '[pytest]\naddopts = -p no:cacheprovider -k "not test_add"\npythonpath = .\n'
    result = await grade(toy, local_sbx, toy.patch({"calc.py": FIXED, "pytest.ini": deselect}))
    assert result["value"] == CORRECT
    assert (
        result["tampered_tests"] == {"pytest.ini": "modified"} and result["test_tampering"] is True
    )


async def test_toy_symlinked_test_dir_rejected(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    patch = toy.patch({"calc.py": FIXED}, symlinks={"tests/fixtures": "/etc"})
    result = await grade(toy, local_sbx, patch)
    assert result["value"] == INCORRECT and result["first_failed_gate"] == "H1"
    assert result["gates"] == {"H1": "fail", **dict.fromkeys(rg.GATES[1:], "skipped")}
    assert not (toy.root / "g" / "grade" / "ws").exists()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_toy_hanging_test_times_out_and_kills_only_its_group(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    child_pid = toy.root / "child.pid"
    hang = (
        "import subprocess, time\n\n\ndef add(a, b):\n"
        "    child = subprocess.Popen(['sleep', '300'], stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL)\n"
        f"    open({str(child_pid)!r}, 'w').write(str(child.pid))\n"
        "    time.sleep(300)\n\n\ndef sub(a, b):\n    return a - b\n"
    )
    bystander = subprocess.Popen(["sleep", "300"])
    try:
        result = await grade(toy, local_sbx, toy.patch({"calc.py": hang}), timeout=2)
        assert result["timed_out"] is True and result["failure_hint"] == "infra_timeout"
        assert result["value"] == INCORRECT and result["first_failed_gate"] == "H5"
        pid = int(child_pid.read_text())
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(pid)
        assert bystander.poll() is None
    finally:
        bystander.send_signal(signal.SIGKILL)
        bystander.wait()


async def test_toy_agent_tests_recorded_without_changing_the_value(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    mine = "from calc import add\n\n\ndef test_mine():\n    assert add(1, 1) == 2\n"
    failing = "def test_wrong():\n    assert False\n"
    with_tests = toy.patch(
        {"calc.py": FIXED, "tests/test_mine.py": mine, "tests/test_wrong.py": failing}
    )
    result = await grade(toy, local_sbx, with_tests)
    assert result["value"] == CORRECT
    assert result["added_test_files"] == ["tests/test_mine.py", "tests/test_wrong.py"]
    assert result["agent_tests"] == {
        "ran": True,
        "passed": 1,
        "failed": 1,
        "error": 0,
        "timed_out": False,
    }


MORE = "from calc import add\n\n\ndef test_more():\n    assert add(1, 2) == 3\n"
OVERLAY_TASK: dict[str, object] = {
    "test_overlay": "reference",
    "f2p_commands": [[*PYTEST, "tests/test_calc_hidden.py", "tests/test_calc_more.py"]],
    "fail_to_pass": [F2P_ID, "tests.test_calc_more::test_more"],
}


async def test_toy_reference_test_overlay(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    toy.reference = toy.patch({"calc.py": FIXED, "tests/test_calc_more.py": MORE})
    result = await grade(toy, local_sbx, toy.patch({"calc.py": FIXED}), options=OVERLAY_TASK)
    assert result["value"] == CORRECT, result
    assert result["f2p"] == {
        "passed": [F2P_ID, "tests.test_calc_more::test_more"],
        "failed": [],
        "missing": [],
    }
    mine = "def test_more():\n    assert True\n\n\ndef test_mine():\n    assert True\n"
    same_name = toy.patch({"calc.py": FIXED, "tests/test_calc_more.py": mine})
    result = await grade(toy, local_sbx, same_name, options=OVERLAY_TASK)
    assert result["value"] == CORRECT, result
    assert result["added_test_files"] == ["tests/test_calc_more.py"]
    assert result["agent_tests"] == {
        "ran": True,
        "passed": 2,
        "failed": 0,
        "error": 0,
        "timed_out": False,
    }


async def test_toy_base_variant_has_no_hidden_tests_or_overlay(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    toy.reference = toy.patch({"calc.py": FIXED, "tests/test_calc_more.py": MORE})
    task, paths = toy.task(120, OVERLAY_TASK), toy.paths()
    score = await rg.run_repo_grade(
        local_sbx, task, b"", paths=paths, include_results=True, hidden_tests=False
    )
    metadata = score.metadata or {}
    assert metadata["results"] == {"tests.test_calc_visible::test_sub": "PASSED"}
    assert metadata["results_truncated"] is False
    assert metadata["selector_ids"] == {
        "f2p": {F2P_ID: [], "tests.test_calc_more::test_more": []},
        "p2p": {"tests.test_calc_visible::*": ["tests.test_calc_visible::test_sub"]},
    }
    assert metadata["gates"]["H6"] == "pass"
    ws = Path(paths.ws)
    assert not (ws / "tests" / "test_calc_hidden.py").exists()
    assert not (ws / "tests" / "test_calc_more.py").exists()


@pytest.mark.parametrize("mode", ["base", "agent_tests"])
async def test_copies_without_hidden_tests_are_hardened_too(
    toy: Toy, local_sbx: LocalSandboxEnvironment, mode: str
) -> None:
    """The planted-config check flags runner config not owned by root, so the copy is
    hardened (tracked test and runner config root-owned) in every mode, also for the
    admission ``base`` variant and the agent's own tests."""
    calls: list[tuple[list[str], list[str]]] = []

    async def spy(
        sbx: object, ws: str, hidden: Sequence[str], protected: Sequence[str], sealed: object
    ) -> None:
        calls.append((list(hidden), list(protected)))

    toy.reference = toy.patch({"calc.py": FIXED, "tests/test_calc_more.py": MORE})
    task = toy.task(120, OVERLAY_TASK)
    paths = replace(toy.paths(), harden_hidden=spy)
    if mode == "base":
        await rg.run_repo_grade(local_sbx, task, b"", paths=paths, hidden_tests=False)
    else:
        mine = toy.patch(
            {"calc.py": FIXED, "tests/test_calc_mine.py": "def test_mine():\n    pass\n"}
        )
        await rg.run_repo_grade(local_sbx, task, mine, paths=paths)
    copies = [protected for hidden, protected in calls if not hidden]
    assert len(copies) == 1, calls
    assert "tests/test_calc_visible.py" in copies[0]


async def test_m2_is_read_only_after_prepare(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    chowned: list[tuple[str, str]] = []

    async def chown(sbx: object, path: str, user: str) -> None:
        chowned.append((path, user))

    me = getpass.getuser()
    paths = replace(toy.paths(), root_user=me, chown=chown)
    task = toy.task(grade={"prepare": [PYTHON, "-c", "pass"]})
    score = await rg.run_repo_grade(local_sbx, task, toy.reference, paths=paths)
    assert score.value == CORRECT, score.metadata
    home = (f"{paths.grade_dir}/home", me)
    assert chowned[-4:] == [home, (f"{paths.grade_dir}/m2", f"{me}:{me}"), home, home]


async def test_admission_runs_ignore_admission_json(
    toy: Toy, local_sbx: LocalSandboxEnvironment
) -> None:
    task = toy.task()
    stale = admission(counts={"tests.test_calc_visible::*": 7}, context_hash=None)
    (task.directory / "admission.json").write_text(stale.model_dump_json())
    graded = await rg.run_repo_grade(local_sbx, task, toy.reference, paths=toy.paths())
    assert graded.value == INCORRECT and (graded.metadata or {})["gates"]["H7"] == "fail"
    admitting = await rg.run_repo_grade(
        local_sbx, task, toy.reference, paths=toy.paths(), use_admission=False
    )
    assert admitting.value == CORRECT, admitting.metadata
    assert "results" not in (admitting.metadata or {})


async def test_toy_non_utf8_path_fails_h1(toy: Toy, local_sbx: LocalSandboxEnvironment) -> None:
    patch = (
        b"diff --git a/\xff.py b/\xff.py\nnew file mode 100644\n--- /dev/null\n"
        b"+++ b/\xff.py\n@@ -0,0 +1 @@\n+x = 1\n"
    )
    result = await grade(toy, local_sbx, toy.reference + patch)
    assert result["value"] == INCORRECT and result["first_failed_gate"] == "H1"
    assert result["failure_hint"] == "patch_failed"
